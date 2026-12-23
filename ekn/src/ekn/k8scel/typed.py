"""A custom resource's values, typed by its CRD schema.

The API server gives a rule typed values: `format: duration` is a duration,
`type: number` is a double even when the manifest has `1`, and a list with
`x-kubernetes-list-type: set` ignores order in `==`. This is
k8s.io/apiserver/pkg/cel/common: `UnstructuredToVal` and `SchemaDeclType`.

Kubernetes always asks the left side of `==`: `self.set == [2, 1]` ignores
order, and `[2, 1] == self.set` does not. `values.equal` does that. `List` is a
`list` and not a `ListType`, because Python's own `==` asks a subclass first.
"""

from __future__ import annotations

import copy
import re
from typing import TYPE_CHECKING, Any, Final, cast, override

from celpy import celtypes
from celpy.evaluation import CELEvalError

from ekn.k8scel import gotime
from ekn.k8scel.values import OwnEquality, cel_type, equal, failure, no_overload

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

type Schema = Mapping[str, Any]

#: CEL keywords. A property with one of these names is `__name__` in a rule.
RESERVED: Final = frozenset(
    {
        "true",
        "false",
        "null",
        "in",
        "as",
        "break",
        "const",
        "continue",
        "else",
        "for",
        "function",
        "if",
        "import",
        "let",
        "loop",
        "package",
        "namespace",
        "return",
        "var",
        "void",
        "while",
    }
)
_NAME: Final = re.compile(r"[A-Za-z_./-][A-Za-z0-9_./-]*")
_ESCAPED: Final = {"__": "__underscores__", ".": "__dot__", "-": "__dash__", "/": "__slash__"}
_ESCAPABLE: Final = re.compile(r"__|[./-]")
_ESCAPE: Final = re.compile(r"__[^_]+__")

EMBEDDED: Final = "x-kubernetes-embedded-resource"
INT_OR_STRING: Final = "x-kubernetes-int-or-string"
PRESERVE: Final = "x-kubernetes-preserve-unknown-fields"
LIST_TYPE: Final = "x-kubernetes-list-type"
LIST_KEYS: Final = "x-kubernetes-list-map-keys"


def escape(name: str) -> str | None:
    """A property name as a CEL rule spells it, by Kubernetes' escaping rules.

    `namespace` is a CEL keyword, so a rule reads `self.__namespace__`. A name
    that no rule can spell gives None.
    """
    if name in RESERVED:
        return f"__{name}__"
    if not _NAME.fullmatch(name):
        return None
    return _ESCAPABLE.sub(lambda match: _ESCAPED[match[0]], name)


def subschema(schema: Schema | None, key: str) -> Schema | None:
    """The schema at *key* of *schema*. `additionalProperties: true` is none."""
    found = schema.get(key) if schema is not None else None
    return cast("Schema", found) if isinstance(found, dict) else None


def properties(schema: Schema | None) -> Mapping[str, Schema]:
    return cast("Mapping[str, Schema]", subschema(schema, "properties") or {})


def property_schema(schema: Schema | None, name: str) -> Schema | None:
    """The schema of the value at *name*: a property's, else `additionalProperties`."""
    return properties(schema).get(name) or subschema(schema, "additionalProperties")


def _nullable(schema: Schema | None) -> bool:
    return schema is None or bool(schema.get("nullable"))


def admitted(schema: Schema, value: Any) -> Any:
    """*value* as the API server hands it to validation, before CEL sees it.

    A null that the schema does not allow is dropped, then the defaults are
    filled in. A default does not create the object that holds it.
    """
    value = copy.deepcopy(value)
    _drop_nulls(schema, value)
    _fill(schema, value)
    return value


def _drop_nulls(schema: Schema | None, value: Any) -> None:
    if isinstance(value, dict):
        for name, child in list(value.items()):
            sub = property_schema(schema, name)
            if child is None and sub is not None and not _nullable(sub) and sub.get("default") is None:
                del value[name]
            else:
                _drop_nulls(sub, child)
    elif isinstance(value, list):
        for child in value:
            _drop_nulls(subschema(schema, "items"), child)


def _fill(schema: Schema | None, value: Any) -> None:
    if schema is None:
        return
    if isinstance(value, dict):
        for name, found in properties(schema).items():
            default = found.get("default")
            if default is not None and (name not in value or (value[name] is None and not _nullable(found))):
                value[name] = copy.deepcopy(default)
        for name in value:
            sub = property_schema(schema, name)
            if sub is not None and value[name] is None and not _nullable(sub):
                value[name] = copy.deepcopy(sub.get("default"))
            _fill(sub, value[name])
    elif isinstance(value, list):
        sub = subschema(schema, "items")
        for index, child in enumerate(value):
            if child is None and sub is not None and not _nullable(sub):
                value[index] = copy.deepcopy(sub.get("default"))
            _fill(sub, value[index])


def with_object_meta(schema: Schema) -> Schema:
    """The root of a resource: a rule sees `apiVersion`, `kind`, `metadata.name`
    and `metadata.generateName`, and nothing else of `metadata`."""
    text = {"type": "string"}
    metadata = {"type": "object", "properties": {"name": text, "generateName": text}}
    return {**schema, "properties": {**properties(schema), "apiVersion": text, "kind": text, "metadata": metadata}}


def accessible(schema: Schema) -> bool:
    """Whether a rule can name a value of *schema*: `SchemaDeclType` gives it a type."""
    if schema.get(INT_OR_STRING):
        return True
    match schema.get("type"):
        case "array":
            items = subschema(schema, "items")
            return items is not None and accessible(items)
        case "object":
            additional = subschema(schema, "additionalProperties")
            return additional is None or accessible(additional)
        case found:
            return found in {"string", "boolean", "number", "integer"}


class Preserved:
    """A value under `x-kubernetes-preserve-unknown-fields` with no type.

    No rule can name it. It takes part in the equality of the object around it.
    """

    __slots__ = ("raw",)

    def __init__(self, raw: Any) -> None:
        self.raw = raw

    @override
    def __eq__(self, other: object) -> bool:
        return isinstance(other, Preserved) and _same_json(self.raw, other.raw)

    @override
    def __hash__(self) -> int:
        return hash(repr(self.raw))


def _same_json(left: Any, right: Any) -> bool:
    """`equality.Semantic.DeepEqual`: an int is not a float, and an empty value is a missing one."""
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_same_json(left[key], right[key]) for key in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(map(_same_json, left, right))
    return type(left) is type(right) and left == right


def _reserve(target: celtypes.MapType, names: Iterable[str]) -> None:
    """Give *target* its keys. `None` holds the place of a value until `__getitem__` converts it."""
    for name in names:
        dict.__setitem__(target, celtypes.StringType(name), None)


class Object(celtypes.MapType, OwnEquality):
    """An object with properties, or a map of `additionalProperties`.

    A value is converted when an expression first reads it: a rule reads few
    fields of a big object.

    A property that is null is one of the keys, and a lookup does not find it.
    A lookup also finds a property by its raw name. Both need `dyn(self.x)` or
    a macro over the keys: the type checker wants the escaped name.
    """

    __slots__ = ("_is_map", "_names", "_schema", "raw")

    def __init__(self, schema: Schema, raw: Mapping[str, Any]) -> None:
        super().__init__()
        self._schema = schema
        self.raw = raw
        self._is_map = subschema(schema, "properties") is None
        #: The raw name of each key.
        self._names: dict[str, str] = {}
        for name in raw:
            sub = property_schema(schema, name)
            if sub is not None and accessible(sub):
                self._names[name if self._is_map else escape(name) or name] = name
        _reserve(self, self._names)

    def _find(self, key: str) -> str | None:
        """The raw name of the value that a lookup of *key* finds."""
        name = self._names.get(key)
        if name is None and not self._is_map and key in self._names.values() and not _ESCAPE.search(key):
            name = key
        return None if name is None or (self.raw[name] is None and not self._is_map) else name

    @override
    def __len__(self) -> int:
        return len(self.raw)

    @override
    def __contains__(self, key: object) -> bool:
        return isinstance(key, str) and self._find(key) is not None

    @override
    def __getitem__(self, key: Any) -> Any:
        if not isinstance(key, str):
            raise no_overload("_[_]", self, key)
        name = self._find(key)
        if name is None:
            # Returned, so that a macro over the keys can go on.
            return failure(f"no such key: {key}")
        value: Any = super().__getitem__(key) if key in self._names else None
        if value is None:
            value = self.field(name)
            if key in self._names:
                dict.__setitem__(self, celtypes.StringType(key), value)
        return value

    @override
    def get(self, key: Any, default: Any = None) -> Any:
        if key in self:
            return self[key]
        return super().get(key, default)

    def field(self, name: str) -> Any:
        """The value of a raw name, also one that no rule can name. `KeyError` when it is absent."""
        sub = property_schema(self._schema, name)
        if sub is None or (self.raw[name] is None and subschema(self._schema, "properties") is not None):
            raise KeyError(name)
        return to_cel(sub, self.raw[name])

    def named(self, name: str) -> list[Any]:
        """The value of a raw name, if any. Kubernetes unescapes the raw name, so it does not find `a__dot__b`."""
        if name not in self.raw or (not self._is_map and _ESCAPE.search(name)):
            return []
        try:
            return [self.field(name)]
        except KeyError:
            return []

    @override
    def __eq__(self, other: object) -> bool:
        if not isinstance(other, dict):
            raise no_overload("_==_", self, other)
        if len(self) != len(other):
            return False
        for name, raw in self.raw.items():
            if property_schema(self._schema, name) is None:
                if not isinstance(other, Object):
                    raise no_overload("_==_", self, other)
                if name in other.raw and not _same_json(raw, other.raw[name]):
                    return False
                continue
            # Kubernetes looks the raw name up in both, so a literal with the escaped name is not equal.
            mine, theirs = (_field_or_none(value, name) for value in (self, other))
            if len(mine) != len(theirs) or (mine and not equal(mine[0], theirs[0])):
                return False
        return True

    @override
    def __ne__(self, other: object) -> bool:
        return not self == other

    __hash__ = None  # type: ignore[assignment]  # as every dict


def _field_or_none(value: dict[Any, Any], name: str) -> list[Any]:
    """What `==` finds for a raw name of the left object, if anything."""
    if isinstance(value, Object):
        return value.named(name)
    key = celtypes.StringType(name)
    return [value[key]] if key in value else []


class List(list[Any], OwnEquality):
    """A list with a schema.

    No list type is a subclass of another, for the reason above: a set on the
    right side would answer for an atomic list on the left.
    """

    __slots__ = ()

    @override
    def __eq__(self, other: object) -> bool:
        if not isinstance(other, list):
            raise no_overload("_==_", self, other)
        return len(self) == len(other) and all(equal(mine, theirs) for mine, theirs in zip(self, other, strict=True))

    @override
    def __ne__(self, other: object) -> bool:
        return not self == other

    __hash__ = None  # type: ignore[assignment]  # as every list

    def plus(self, other: list[Any]) -> list[Any]:
        """`self + other`."""
        return celtypes.ListType([*self, *other])


class AtomicList(List):
    """`x-kubernetes-list-type: atomic`, the default."""

    __slots__ = ()


class _Keyed(List):
    """A list whose items have a key."""

    __slots__ = ()

    def key_of(self, item: Any) -> object:
        raise NotImplementedError

    def place_of(self, item: Any) -> object:
        """The key that `==` uses."""
        return self.key_of(item)

    def matches(self, mine: Any, theirs: Any) -> bool:
        """Whether two items with one key are equal."""
        raise NotImplementedError

    @override
    def __eq__(self, other: object) -> bool:
        if not isinstance(other, list):
            raise no_overload("_==_", self, other)
        if len(self) != len(other):
            return False
        mine = {self.place_of(item): item for item in self}
        seen: set[object] = set()
        for item in other:
            key = self.place_of(item)
            if key not in mine or not self.matches(mine[key], item):
                return False
            seen.add(key)
        return len(seen) == len(mine)

    __hash__ = None  # type: ignore[assignment]  # as every list


def _scalar(value: Any) -> tuple[type, Any]:
    """A key that does not mix `1` and `true`."""
    if isinstance(value, CELEvalError):
        raise value
    return cel_type(value), value


class SetList(_Keyed):
    """`x-kubernetes-list-type: set`: `==` ignores order, and `+` is the union."""

    __slots__ = ()

    @override
    def key_of(self, item: Any) -> object:
        if isinstance(item, list | dict):
            raise TypeError("listSet operations are only supported on lists of scalar values")
        return _scalar(item)

    @override
    def matches(self, mine: Any, theirs: Any) -> bool:
        return True

    @override
    def plus(self, other: list[Any]) -> list[Any]:
        items = list(self)
        seen = {self.key_of(item) for item in items}
        for item in other:
            key = self.key_of(item)
            if key not in seen:
                seen.add(key)
                items.append(item)
        return SetList(items)


class MapList(_Keyed):
    """`x-kubernetes-list-type: map`: `==` compares by key, and `+` replaces an item with the same keys."""

    __slots__ = ("keys",)

    def __init__(self, items: Sequence[Any], keys: Sequence[str]) -> None:
        super().__init__(items)
        self.keys = tuple(keys)

    @override
    def key_of(self, item: Any) -> object:
        def part(key: str) -> object:
            value = item[key] if isinstance(item, dict) and key in item else None
            return None if isinstance(value, CELEvalError) else _scalar(value)

        return tuple(map(part, self.keys))

    @override
    def place_of(self, item: Any) -> object:
        """Kubernetes looks the escaped name up in the JSON object.

        So a key such as `a-b` is absent from every item. An item that is not
        an object of a schema, as in a literal, is equal to none.
        """
        if not isinstance(item, Object):
            return object()
        values = [item.raw.get(key) for key in self.keys]
        return tuple((type(value), value) for value in values)

    @override
    def matches(self, mine: Any, theirs: Any) -> bool:
        return equal(mine, theirs)

    @override
    def plus(self, other: list[Any]) -> list[Any]:
        items = list(self)
        places = {self.key_of(item): index for index, item in enumerate(items)}
        for item in other:
            place = places.get(self.key_of(item))
            if place is None:
                items.append(item)
            else:
                items[place] = item
        return MergedList(items, self.keys)


class MergedList(MapList):
    """What `+` gives for a map list. Unlike a map list of the resource, it finds a key such as `a-b`."""

    __slots__ = ()

    @override
    def place_of(self, item: Any) -> object:
        return self.key_of(item)


_FORMATS: Final[Mapping[str, Callable[[str], Any]]] = {
    "duration": gotime.format_duration,
    "date": gotime.format_date,
    "date-time": gotime.format_datetime,
    "byte": gotime.format_byte,
}


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _scalar_value(schema: Schema, value: Any) -> Any:
    kind = schema.get("type")
    if kind == "string" and isinstance(value, str):
        convert = _FORMATS.get(str(schema.get("format", "")), celtypes.StringType)
        try:
            return convert(value)
        except ValueError as exc:
            return failure(str(exc))
    if kind == "number" and (_is_int(value) or isinstance(value, float)):
        return celtypes.DoubleType(value)
    if kind == "integer" and _is_int(value):
        return celtypes.IntType(value)
    if kind == "boolean" and isinstance(value, bool):
        return celtypes.BoolType(value)
    if kind is None and schema.get(PRESERVE):
        return Preserved(value)
    return failure(f"invalid data, expected {kind}, got {type(value).__name__}")


def _list(schema: Schema, value: list[Any]) -> Any:
    items = subschema(schema, "items")
    if items is None:
        return failure("invalid array type, expected Items with a non-empty Schema")
    found = [to_cel(items, item) for item in value]
    match schema.get(LIST_TYPE):
        case "map":
            return MapList(found, [escape(str(key)) or str(key) for key in schema.get(LIST_KEYS) or []])
        case "set":
            return SetList(found)
        case _:
            return AtomicList(found)


def to_cel(schema: Schema, value: Any) -> Any:
    """`UnstructuredToVal`: *value* as CEL has it. A value that does not fit *schema* is an error value."""
    if value is None:
        return None if schema.get("nullable") else failure("invalid data, got null for schema with nullable=false")
    if schema.get(INT_OR_STRING):
        if isinstance(value, str):
            return celtypes.StringType(value)
        if _is_int(value):
            return celtypes.IntType(value)
        return failure("invalid data, expected XIntOrString value to be either a string or integer")
    if schema.get("type") == "object" and isinstance(value, dict):
        return Object(with_object_meta(schema) if schema.get(EMBEDDED) else schema, value)
    if schema.get("type") == "array" and isinstance(value, list):
        return _list(schema, value)
    return _scalar_value(schema, value)


class Raw(celtypes.MapType):
    """An untyped object, as an admission policy reads it: every key as it is.

    `json_to_cel` of nixlab3's 201 CRDs took 0.62s, for policies that read
    three fields of each, so a value is converted when it is first read. The
    keys are real from the start, so `in`, `size` and the macros see them.
    """

    __slots__ = ("_unread",)

    def __init__(self, raw: Mapping[str, Any]) -> None:
        super().__init__()
        self._unread = dict(raw)
        # `None` holds each key's place until `__getitem__` converts its value.
        _reserve(self, raw)

    @override
    def __getitem__(self, key: Any) -> Any:
        value = super().__getitem__(key)
        if value is None and key in self._unread:
            value = raw_to_cel(self._unread.pop(key))
            dict.__setitem__(self, key, value)
        return value

    @override
    def get(self, key: Any, default: Any = None) -> Any:
        if key in self:
            return self[key]
        return super().get(key, default)

    @override
    def __eq__(self, other: object) -> bool:
        return super().__eq__(other)

    __hash__ = None  # type: ignore[assignment]  # as every dict


def raw_to_cel(value: Any) -> Any:
    """JSON as CEL, with no schema: a whole number is an int, any other a double."""
    match value:
        case None:
            return None
        case dict():
            return Raw(cast("dict[str, Any]", value))
        case list():
            return celtypes.ListType([raw_to_cel(item) for item in value])
        case bool():
            return celtypes.BoolType(value)
        case int():
            return celtypes.IntType(value)
        case float():
            return celtypes.DoubleType(value)
        case _:
            return celtypes.StringType(value)
