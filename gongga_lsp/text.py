"""UTF-16 LSP positions and text edits shared by sync and rename."""

from .errors import LSPError, ProtocolError


def utf16_length(text):
    return len(text.encode("utf-16-le")) // 2


def offset_at(text, position):
    if not isinstance(position, dict) or not isinstance(position.get("line"), int):
        raise ProtocolError("invalid LSP position", -32602)
    line_number = position["line"]
    character = position.get("character")
    if not isinstance(character, int) or character < 0 or line_number < 0:
        raise ProtocolError("invalid LSP position", -32602)
    lines = text.splitlines(keepends=True)
    if not lines:
        lines = [""]
    if line_number >= len(lines):
        raise ProtocolError("LSP position line is past the document", -32602)
    start = sum(len(line) for line in lines[:line_number])
    line = lines[line_number]
    units = 0
    for index, value in enumerate(line):
        if units == character:
            return start + index
        units += utf16_length(value)
        if units > character:
            raise ProtocolError("LSP position splits a UTF-16 surrogate pair", -32602)
    if units == character:
        return start + len(line)
    raise ProtocolError("LSP position character is past the line", -32602)


def offset_by_utf16(text, start, units):
    if units < 0:
        raise ProtocolError("negative LSP range length", -32602)
    consumed = 0
    for index, value in enumerate(text):
        if consumed == units:
            return start + index
        consumed += utf16_length(value)
        if consumed > units:
            raise ProtocolError("LSP range splits a UTF-16 surrogate pair", -32602)
    if consumed == units:
        return len(text)
    raise ProtocolError("LSP range is past the document", -32602)


def _line_text(text, line):
    if not isinstance(line, int) or line < 1:
        raise ProtocolError("line is 1-based", -32602)
    lines = text.splitlines(keepends=True)
    if not lines:
        lines = [""]
    if line > len(lines):
        raise ProtocolError("line is past the document", -32602)
    return lines[line - 1]


def position_from_line_column(text, line, column):
    if not isinstance(column, int) or column < 1:
        raise ProtocolError("column is 1-based", -32602)
    position = {"line": line - 1, "character": column - 1}
    offset_at(text, position)
    return position


def position_from_line_at(text, line, at):
    if not isinstance(at, str) or not at:
        raise ProtocolError("at must be non-empty symbol text", -32602)
    value = _line_text(text, line)
    columns = []
    start = 0
    while True:
        index = value.find(at, start)
        if index < 0:
            break
        columns.append(utf16_length(value[:index]) + 1)
        start = index + 1
    if not columns:
        raise LSPError(f"{at!r} does not occur on line {line}", -32602)
    if len(columns) > 1:
        listed = ", ".join(str(column) for column in columns)
        raise LSPError(
            f"{at!r} occurs {len(columns)} times on line {line}; "
            f"choose --column (columns: {listed})",
            -32602,
        )
    return position_from_line_column(text, line, columns[0])


def apply_content_changes(text, changes):
    if not isinstance(changes, list):
        raise ProtocolError("didChange contentChanges must be a list", -32602)
    for change in changes:
        if not isinstance(change, dict) or not isinstance(change.get("text"), str):
            raise ProtocolError("invalid didChange content change", -32602)
        if "range" not in change:
            text = change["text"]
            continue
        range_value = change["range"]
        if not isinstance(range_value, dict):
            raise ProtocolError("invalid didChange range", -32602)
        start = offset_at(text, range_value.get("start"))
        end = offset_at(text, range_value.get("end"))
        if end < start:
            raise ProtocolError("didChange range ends before it starts", -32602)
        length = range_value.get("rangeLength")
        if length is not None:
            if not isinstance(length, int) or length < 0:
                raise ProtocolError("invalid didChange rangeLength", -32602)
            end = offset_by_utf16(text, start, length)
        text = text[:start] + change["text"] + text[end:]
    return text


def apply_text_edits(text, edits):
    if not isinstance(edits, list):
        raise ProtocolError("WorkspaceEdit edits must be a list", -32602)
    changes = []
    for edit in edits:
        if not isinstance(edit, dict) or not isinstance(edit.get("newText"), str):
            raise ProtocolError("invalid WorkspaceEdit text edit", -32602)
        range_value = edit.get("range")
        if not isinstance(range_value, dict):
            raise ProtocolError("WorkspaceEdit text edit has no range", -32602)
        start = offset_at(text, range_value.get("start"))
        end = offset_at(text, range_value.get("end"))
        if end < start:
            raise ProtocolError("WorkspaceEdit range ends before it starts", -32602)
        changes.append((start, end, edit["newText"]))
    for start, end, replacement in sorted(
        changes, key=lambda item: (item[0], item[1]), reverse=True
    ):
        text = text[:start] + replacement + text[end:]
    return text
