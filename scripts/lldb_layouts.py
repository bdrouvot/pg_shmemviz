"""Run inside LLDB to export selected C structure layouts as JSON."""

from __future__ import print_function

import json
import os

import lldb


OUTPUT = os.environ["PG_SHMEMVIZ_LAYOUT_OUTPUT"]
ROOT_NAMES = json.loads(os.environ["PG_SHMEMVIZ_LAYOUT_TYPES"])

target = lldb.debugger.GetSelectedTarget()
layouts = {}
warnings = []
registered = {}


def safe_size(type_object):
    try:
        return int(type_object.GetByteSize())
    except (AttributeError, TypeError, ValueError):
        return 0


def clean_name(value):
    name = str(value or "")
    for prefix in ("struct ", "union ", "enum "):
        if name.startswith(prefix):
            return name[len(prefix):]
    return name


def canonical_type(type_object):
    canonical = type_object.GetCanonicalType()
    return canonical if canonical.IsValid() else type_object


def canonical_name(type_object, fallback):
    canonical = canonical_type(type_object)
    return clean_name(canonical.GetName() or fallback or type_object.GetName())


def basic_type(type_object):
    try:
        return canonical_type(type_object).GetBasicType()
    except AttributeError:
        return getattr(lldb, "eBasicTypeInvalid", 0)


def basic_types(*names):
    return {
        getattr(lldb, name)
        for name in names
        if hasattr(lldb, name)
    }


# LLDB groups primitive C types as builtins. BasicType keeps the distinctions
# needed by the viewer.
UNSIGNED_TYPES = basic_types(
    "eBasicTypeUnsignedChar",
    "eBasicTypeUnsignedWChar",
    "eBasicTypeUnsignedShort",
    "eBasicTypeUnsignedInt",
    "eBasicTypeUnsignedLong",
    "eBasicTypeUnsignedLongLong",
    "eBasicTypeUnsignedInt128",
)
FLOAT_TYPES = basic_types(
    "eBasicTypeHalf",
    "eBasicTypeFloat",
    "eBasicTypeDouble",
    "eBasicTypeLongDouble",
    "eBasicTypeFloatComplex",
    "eBasicTypeDoubleComplex",
    "eBasicTypeLongDoubleComplex",
)
BOOLEAN_TYPES = basic_types("eBasicTypeBool")
VOID_TYPES = basic_types("eBasicTypeVoid")


def integer_signed(type_object):
    value = basic_type(type_object)
    if value in UNSIGNED_TYPES or value in BOOLEAN_TYPES:
        return False
    name = clean_name(canonical_type(type_object).GetName())
    return not (
        "unsigned" in name
        or name in ("size_t", "uintptr_t", "Oid", "TransactionId")
    )


def enum_integer_type(type_object):
    canonical = canonical_type(type_object)
    try:
        integer_type = canonical.GetEnumerationIntegerType()
    except AttributeError:
        return canonical
    return integer_type if integer_type.IsValid() else canonical


def enum_values(type_object):
    values = {}
    try:
        members = canonical_type(type_object).GetEnumMembers()
        signed = integer_signed(enum_integer_type(type_object))
        for index in range(members.GetSize()):
            member = members.GetTypeEnumMemberAtIndex(index)
            if signed:
                value = member.GetValueAsSigned()
            else:
                value = member.GetValueAsUnsigned()
            values[str(int(value))] = member.GetName()
    except (AttributeError, TypeError, ValueError):
        pass
    return values


def has_type_class(type_object, name):
    value = getattr(lldb, name, 0)
    return bool(value and canonical_type(type_object).GetTypeClass() & value)


def type_kind(type_object):
    if has_type_class(type_object, "eTypeClassPointer"):
        return "pointer"
    if has_type_class(type_object, "eTypeClassArray"):
        return "array"
    if has_type_class(type_object, "eTypeClassStruct"):
        return "struct"
    if has_type_class(type_object, "eTypeClassUnion"):
        return "union"
    if has_type_class(type_object, "eTypeClassEnumeration"):
        return "enum"
    if basic_type(type_object) in BOOLEAN_TYPES:
        return "boolean"
    if basic_type(type_object) in FLOAT_TYPES:
        return "float"
    if basic_type(type_object) in VOID_TYPES:
        return "void"
    if has_type_class(type_object, "eTypeClassFunction"):
        return "function"
    if has_type_class(type_object, "eTypeClassBuiltin"):
        return "integer"
    return "other"


def describe_type(type_object, hint):
    original_name = clean_name(type_object.GetName() or hint)
    canonical = canonical_type(type_object)
    kind = type_kind(canonical)
    descriptor = {
        "name": original_name,
        "size": safe_size(type_object),
    }

    if kind == "pointer":
        target_type = canonical.GetPointeeType()
        descriptor.update(
            {
                "kind": "pointer",
                "target": clean_name(target_type.GetName()),
                "target_kind": type_kind(target_type),
                "target_size": safe_size(target_type),
                "signed": False,
            }
        )
    elif kind == "array":
        element = canonical.GetArrayElementType()
        count = None
        try:
            count = int(canonical.GetNumberOfElements())
        except (AttributeError, TypeError, ValueError):
            element_size = safe_size(element)
            if element_size:
                count = safe_size(canonical) // element_size
        descriptor.update(
            {
                "kind": "array",
                "count": count,
                "element": describe_type(element, hint + "[]"),
            }
        )
    elif kind in ("struct", "union"):
        key = canonical_name(canonical, hint)
        descriptor.update({"kind": kind, "layout": key})
        register_layout(canonical, key, False)
    elif kind == "enum":
        integer_type = enum_integer_type(canonical)
        descriptor.update(
            {
                "kind": "enum",
                "signed": integer_signed(integer_type),
                "values": enum_values(canonical),
            }
        )
    elif kind == "boolean":
        descriptor.update({"kind": "boolean", "signed": False})
    elif kind == "integer":
        descriptor.update(
            {"kind": "integer", "signed": integer_signed(type_object)}
        )
    else:
        descriptor.update({"kind": kind})
    return descriptor


def register_layout(type_object, key, root):
    canonical = canonical_type(type_object)
    kind = type_kind(canonical)
    type_name = clean_name(canonical.GetName()) or key
    identity = "%s:%s:%d" % (
        kind,
        type_name,
        safe_size(canonical),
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

    # Register before walking fields so recursive layouts terminate and
    # typedef aliases can reuse the completed layout.
    registered[identity] = key
    layout = {
        "name": key,
        "kind": kind,
        "size": safe_size(canonical),
        "root": bool(root),
        "fields": [],
    }
    layouts[key] = layout

    try:
        field_count = canonical.GetNumberOfFields()
    except (AttributeError, TypeError, ValueError) as error:
        warnings.append("could not inspect %s: %s" % (key, error))
        return key

    anonymous_index = 0
    for index in range(field_count):
        field = canonical.GetFieldAtIndex(index)
        if not field.IsValid():
            continue
        try:
            bitpos = int(field.GetOffsetInBits())
        except (AttributeError, TypeError, ValueError):
            continue
        name = field.GetName()
        if not name:
            anonymous_index += 1
            name = "<anonymous-%d>" % anonymous_index
        field_type = field.GetType()
        bitsize = 0
        try:
            if field.IsBitfield():
                bitsize = int(field.GetBitfieldSizeInBits())
        except (AttributeError, TypeError, ValueError):
            pass
        size = safe_size(field_type)
        # Include leading bits when a bitfield starts partway through a byte.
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


def executable_path():
    file_spec = target.GetExecutable()
    directory = file_spec.GetDirectory() or ""
    filename = file_spec.GetFilename() or ""
    return os.path.join(directory, filename)


if not target.IsValid():
    warnings.append("LLDB has no selected target")
else:
    for root_name in ROOT_NAMES:
        root_type = target.FindFirstType(root_name)
        if root_type.IsValid():
            register_layout(root_type, root_name, True)
        else:
            warnings.append("%s: type not found" % root_name)

document = {
    "schema_version": 1,
    "generator": "lldb-dwarf",
    "executable": executable_path() if target.IsValid() else None,
    "layouts": layouts,
    "warnings": warnings,
}
with open(OUTPUT, "w") as stream:
    json.dump(document, stream, separators=(",", ":"), sort_keys=True)
