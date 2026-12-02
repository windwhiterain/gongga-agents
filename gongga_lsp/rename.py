"""System-level rename: prepare, request, then apply a WorkspaceEdit transaction."""

import os
import stat
import tempfile
from pathlib import Path

from .documents import file_uri_to_path, path_to_file_uri, read_document
from .errors import LSPError, ProtocolError
from .text import (
    apply_text_edits,
    position_from_line_at,
    position_from_line_column,
)


def _read_state(uri):
    path = file_uri_to_path(uri)
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return path, None, None
    except OSError as error:
        raise LSPError(f"cannot read {path}: {error}") from error
    try:
        return path, data, data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise LSPError(f"{path} is not UTF-8: {error}") from error


def _edit_targets(workspace_edit):
    if not isinstance(workspace_edit, dict):
        raise ProtocolError("rename did not return a WorkspaceEdit", -32603)
    targets = {}
    changes = workspace_edit.get("changes")
    if isinstance(changes, dict):
        for uri in changes:
            path = file_uri_to_path(uri)
            targets[os.path.normcase(str(path))] = path
    document_changes = workspace_edit.get("documentChanges")
    if isinstance(document_changes, list):
        for change in document_changes:
            if not isinstance(change, dict):
                raise ProtocolError("invalid documentChanges entry", -32603)
            if "textDocument" in change:
                targets[
                    os.path.normcase(
                        str(file_uri_to_path(change["textDocument"]["uri"]))
                    )
                ] = file_uri_to_path(change["textDocument"]["uri"])
            kind = change.get("kind")
            if kind in {"renameOperation", "createOperation", "deleteOperation"}:
                for name in ("oldUri", "newUri", "uri"):
                    if name in change:
                        path = file_uri_to_path(change[name])
                        targets[os.path.normcase(str(path))] = path
    return targets


def _atomic_write(path, data, mode=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        if os.name != "nt":
            os.fchmod(descriptor, mode if mode is not None else 0o600)
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _commit_states(states, originals):
    writes = []
    deletes = []
    for path, text in states.items():
        original = originals[path]
        original_text = original[2]
        if text == original_text:
            continue
        if text is None:
            deletes.append(path)
        else:
            mode = None
            if original[1] is not None:
                mode = stat.S_IMODE(path.stat().st_mode)
            writes.append((path, text.encode("utf-8"), mode))

    modes = {
        path: stat.S_IMODE(path.stat().st_mode)
        for path in states
        if originals[path][1] is not None
    }
    temporary_files = []
    replaced = []
    removed = []
    try:
        for path, data, mode in writes:
            path.parent.mkdir(parents=True, exist_ok=True)
            descriptor, temporary = tempfile.mkstemp(
                prefix=f".{path.name}.", dir=path.parent
            )
            temporary_files.append((path, Path(temporary)))
            if os.name != "nt":
                os.fchmod(descriptor, mode if mode is not None else 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        for path, temporary in temporary_files:
            os.replace(temporary, path)
            replaced.append(path)
        for path in deletes:
            try:
                path.unlink()
                removed.append(path)
            except FileNotFoundError:
                pass
    except Exception:
        for path in reversed(replaced):
            original = originals[path][1]
            if original is None:
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
            else:
                _atomic_write(path, original, modes[path])
        for path in reversed(removed):
            original = originals[path][1]
            if original is not None:
                _atomic_write(path, original, modes[path])
        raise
    finally:
        for _, temporary in temporary_files:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
    return [path for path, _, _ in writes] + deletes


def apply_workspace_edit(workspace_edit):
    """Read and validate every target before committing any filesystem change."""
    targets = _edit_targets(workspace_edit)
    originals = {}
    states = {}
    for path in targets.values():
        originals[path] = _read_state(path_to_file_uri(path))
        states[path] = originals[path][2]

    document_changes = workspace_edit.get("documentChanges")
    if document_changes is not None:
        if not isinstance(document_changes, list):
            raise ProtocolError("documentChanges must be a list", -32603)
        for change in document_changes:
            kind = change.get("kind")
            if kind is None and "textDocument" in change:
                path = file_uri_to_path(change["textDocument"]["uri"])
                if states.get(path) is None:
                    raise ProtocolError("edit names a missing document", -32603)
                states[path] = apply_text_edits(states[path], change.get("edits"))
            elif kind == "renameOperation":
                old_path = file_uri_to_path(change["oldUri"])
                new_path = file_uri_to_path(change["newUri"])
                if states.get(old_path) is None:
                    raise ProtocolError("rename source does not exist", -32603)
                if states.get(new_path) is not None:
                    raise ProtocolError("rename target already exists", -32603)
                states[new_path] = states[old_path]
                states[old_path] = None
            elif kind == "createOperation":
                path = file_uri_to_path(change["uri"])
                if states.get(path) is not None:
                    raise ProtocolError("create target already exists", -32603)
                edit = change.get("options", {})
                if not isinstance(edit, dict):
                    raise ProtocolError("invalid create options", -32603)
                states[path] = edit.get("newText", "")
            elif kind == "deleteOperation":
                path = file_uri_to_path(change["uri"])
                if states.get(path) is None:
                    raise ProtocolError("delete target does not exist", -32603)
                states[path] = None
            else:
                raise ProtocolError(f"unsupported documentChanges kind: {kind}", -32603)
    else:
        changes = workspace_edit.get("changes") or {}
        if not isinstance(changes, dict):
            raise ProtocolError("WorkspaceEdit changes must be an object", -32603)
        for uri, edits in changes.items():
            path = file_uri_to_path(uri)
            if states.get(path) is None:
                raise ProtocolError("edit names a missing document", -32603)
            states[path] = apply_text_edits(states[path], edits)

    changed_paths = _commit_states(states, originals)
    return sorted(path_to_file_uri(path) for path in changed_paths)


async def rename(client, uri, line, new_name, *, at=None, column=None):
    if not isinstance(new_name, str) or not new_name:
        raise LSPError("new-name must be a non-empty string", -32602)
    if (at is None) == (column is None):
        raise LSPError("rename requires exactly one of at or column", -32602)
    _, text = read_document(uri)
    await client.sync(uri, text, client.location.language_id)
    position = (
        position_from_line_at(text, line, at)
        if at is not None
        else position_from_line_column(text, line, column)
    )
    params = {"textDocument": {"uri": uri}, "position": position}
    capabilities = client.hello.get("capabilities") or {}
    if capabilities.get("renameProvider"):
        try:
            await client.request("textDocument/prepareRename", params)
        except LSPError as error:
            if error.code != -32601:
                raise
    workspace_edit = await client.request(
        "textDocument/rename", {**params, "newName": new_name}
    )
    changed_files = apply_workspace_edit(workspace_edit)
    for changed_uri in changed_files:
        path = file_uri_to_path(changed_uri)
        if path.is_file():
            _, changed_text = read_document(changed_uri)
            await client.sync(changed_uri, changed_text, client.location.language_id)
        else:
            await client.notify(
                "textDocument/didClose", {"textDocument": {"uri": changed_uri}}
            )
    return {"workspace_edit": workspace_edit, "changed_files": changed_files}
