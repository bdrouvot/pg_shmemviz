"""Run inside GDB to export selected C structure layouts as JSON."""

from __future__ import print_function

import json
import os

import gdb


OUTPUT = os.environ["PG_SHMEMVIZ_LAYOUT_OUTPUT"]
ROOT_NAMES = json.loads(os.environ["PG_SHMEMVIZ_LAYOUT_TYPES"])

layouts = {}
warnings = []
registered = {}


def safe_size(type_object):
    try:
        return int(type_object.sizeof)
    except (gdb.error, AttributeError, TypeError):
        return 0


def clean_name(value):
    name = str(value)
    for prefix in ("struct ", "union ", "enum "):
        if name.startswith(prefix):
            return name[len(prefix):]
    return name


def canonical_name(type_object, fallback):
    stripped = type_object.strip_typedefs()
    tag = getattr(stripped, "tag", None)
    return clean_name(tag or fallback or stripped)


def integer_signed(type_object):
    name = clean_name(type_object.strip_typedefs())
    return not (
        "unsigned" in name
        or name in ("size_t", "uintptr_t", "Oid", "TransactionId")
    )


def enum_values(type_object):
    values = {}
    try:
        for field in type_object.fields():
            if hasattr(field, "enumval"):
                values[str(int(field.enumval))] = field.name
    except gdb.error:
        pass
    return values


def type_kind(type_object):
    code = type_object.strip_typedefs().code
    return {
        gdb.TYPE_CODE_PTR: "pointer",
        gdb.TYPE_CODE_ARRAY: "array",
        gdb.TYPE_CODE_STRUCT: "struct",
        gdb.TYPE_CODE_UNION: "union",
        gdb.TYPE_CODE_ENUM: "enum",
        gdb.TYPE_CODE_BOOL: "boolean",
        gdb.TYPE_CODE_INT: "integer",
        gdb.TYPE_CODE_FLT: "float",
        gdb.TYPE_CODE_FUNC: "function",
        gdb.TYPE_CODE_VOID: "void",
    }.get(code, "other")


def describe_type(type_object, hint):
    original_name = clean_name(type_object)
    stripped = type_object.strip_typedefs()
    code = stripped.code
    descriptor = {
        "name": original_name,
        "size": safe_size(type_object),
    }

    if code == gdb.TYPE_CODE_PTR:
        target = stripped.target()
        descriptor.update(
            {
                "kind": "pointer",
                "target": clean_name(target),
                "target_kind": type_kind(target),
                "target_size": safe_size(target),
                "signed": False,
            }
        )
    elif code == gdb.TYPE_CODE_ARRAY:
        element = stripped.target()
        count = None
        try:
            lower, upper = stripped.range()
            count = max(0, int(upper) - int(lower) + 1)
        except (gdb.error, AttributeError, TypeError):
            pass
        descriptor.update(
            {
                "kind": "array",
                "count": count,
                "element": describe_type(element, hint + "[]"),
            }
        )
    elif code in (gdb.TYPE_CODE_STRUCT, gdb.TYPE_CODE_UNION):
        key = canonical_name(stripped, hint)
        descriptor.update(
            {
                "kind": "union" if code == gdb.TYPE_CODE_UNION else "struct",
                "layout": key,
            }
        )
        register_layout(stripped, key, False)
    elif code == gdb.TYPE_CODE_ENUM:
        descriptor.update(
            {
                "kind": "enum",
                "signed": integer_signed(type_object),
                "values": enum_values(stripped),
            }
        )
    elif code == gdb.TYPE_CODE_BOOL:
        descriptor.update({"kind": "boolean", "signed": False})
    elif code == gdb.TYPE_CODE_INT:
        descriptor.update(
            {"kind": "integer", "signed": integer_signed(type_object)}
        )
    elif code == gdb.TYPE_CODE_FLT:
        descriptor.update({"kind": "float"})
    elif code == gdb.TYPE_CODE_FUNC:
        descriptor.update({"kind": "function"})
    elif code == gdb.TYPE_CODE_VOID:
        descriptor.update({"kind": "void"})
    else:
        descriptor.update({"kind": "other"})
    return descriptor


def register_layout(type_object, key, root):
    stripped = type_object.strip_typedefs()
    identity = "%s:%s:%d" % (
        stripped.code,
        clean_name(stripped),
        safe_size(stripped),
    )
    existing = registered.get(identity)
    if existing:
        if root:
            layouts[existing]["root"] = True
            if existing != key and key not in layouts:
                alias = dict(layouts[existing])
                alias["name"] = key
                alias["root"] = True
                layouts[key] = alias
        return existing

    registered[identity] = key
    kind = "union" if stripped.code == gdb.TYPE_CODE_UNION else "struct"
    layout = {
        "name": key,
        "kind": kind,
        "size": safe_size(stripped),
        "root": bool(root),
        "fields": [],
    }
    layouts[key] = layout

    try:
        fields = stripped.fields()
    except gdb.error as error:
        warnings.append("could not inspect %s: %s" % (key, error))
        return key

    anonymous_index = 0
    for field in fields:
        if getattr(field, "is_base_class", False):
            continue
        bitpos = getattr(field, "bitpos", None)
        if bitpos is None:
            continue
        try:
            bitpos = int(bitpos)
        except (TypeError, ValueError):
            continue
        name = field.name
        if not name:
            anonymous_index += 1
            name = "<anonymous-%d>" % anonymous_index
        field_type = field.type
        bitsize = int(getattr(field, "bitsize", 0) or 0)
        size = safe_size(field_type)
        if bitsize:
            size = max(1, (bitpos % 8 + bitsize + 7) // 8)
        layout["fields"].append(
            {
                "name": name,
                "offset": bitpos // 8,
                "bit_offset": bitpos % 8 if bitsize else None,
                "bitsize": bitsize or None,
                "size": size,
                "type": describe_type(field_type, key + "." + name),
            }
        )
    return key


for root_name in ROOT_NAMES:
    try:
        root_type = gdb.lookup_type(root_name)
        register_layout(root_type, root_name, True)
    except gdb.error as error:
        warnings.append("%s: %s" % (root_name, error))

document = {
    "schema_version": 1,
    "generator": "gdb-dwarf",
    "executable": gdb.current_progspace().filename,
    "layouts": layouts,
    "warnings": warnings,
}
with open(OUTPUT, "w") as stream:
    json.dump(document, stream, separators=(",", ":"), sort_keys=True)
