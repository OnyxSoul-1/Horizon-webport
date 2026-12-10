#!/usr/bin/env python3
"""Apply Horizon's browser flat-draw workaround to the bundled wasm.

Upstream fix: nobuildersnotools/horizon-web commit fdc68bfe0847 (2026-11-17).
That source makes gfx::flat::wanted() return false for wasm32, because the
Chrome/Windows/DX12 indirect-draw emulation produced flickering terrain and
see-through holes. This narrowly patches the equivalent compiled function in
the older bundled wasm; it does not alter any other function or game data.

The wasm-bindgen name section is used to locate the exact function. Its body is
replaced by `return false`, padded with no-ops to preserve all binary offsets.
The four files are reassembled/split at the same 20 MiB boundaries expected by
main.js. Re-running this script is safe (the replacement is idempotent).
"""
from pathlib import Path

PKG = Path(__file__).parent / "pkg"
PREFIX = "horizon-client_bg.wasm.part"
PARTS = 4
PART_SIZE = 20 * 1024 * 1024
TARGET = "::gfx::flat::wanted"


def uleb(data: bytes, pos: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        if pos >= len(data):
            raise ValueError("truncated wasm LEB128")
        byte = data[pos]
        pos += 1
        value |= (byte & 0x7f) << shift
        if byte < 0x80:
            return value, pos
        shift += 7
        if shift > 35:
            raise ValueError("invalid wasm LEB128")


def sections(data: bytes):
    if data[:8] != b"\0asm\x01\0\0\0":
        raise ValueError("not a WebAssembly v1 module")
    pos = 8
    while pos < len(data):
        section_start = pos
        section_id = data[pos]
        pos += 1
        size, payload = uleb(data, pos)
        end = payload + size
        if end > len(data):
            raise ValueError("truncated wasm section")
        yield section_id, section_start, payload, end
        pos = end


def imported_function_count(data: bytes) -> int:
    for section_id, _, payload, end in sections(data):
        if section_id != 2:
            continue
        pos = payload
        count, pos = uleb(data, pos)
        functions = 0
        for _ in range(count):
            for _ in range(2):
                length, pos = uleb(data, pos)
                pos += length
            kind = data[pos]
            pos += 1
            if kind == 0:  # function: type index
                functions += 1
                _, pos = uleb(data, pos)
            elif kind == 1:  # table: ref type, limits
                pos += 1
                flags, pos = uleb(data, pos)
                _, pos = uleb(data, pos)
                if flags & 1:
                    _, pos = uleb(data, pos)
            elif kind == 2:  # memory: limits
                flags, pos = uleb(data, pos)
                _, pos = uleb(data, pos)
                if flags & 1:
                    _, pos = uleb(data, pos)
            elif kind == 3:  # global: value type, mutability
                pos += 2
            elif kind == 4:  # tag: attribute, type index
                pos += 1
                _, pos = uleb(data, pos)
            else:
                raise ValueError(f"unknown wasm import kind {kind}")
            if pos > end:
                raise ValueError("truncated wasm import section")
        return functions
    return 0


def find_named_function(data: bytes) -> tuple[int, str]:
    matches = []
    for section_id, _, payload, end in sections(data):
        if section_id != 0:
            continue
        name_len, pos = uleb(data, payload)
        custom_name = data[pos : pos + name_len]
        pos += name_len
        if custom_name != b"name":
            continue
        while pos < end:
            subsection = data[pos]
            pos += 1
            size, pos = uleb(data, pos)
            subsection_end = pos + size
            if subsection == 1:  # function name map
                count, pos = uleb(data, pos)
                for _ in range(count):
                    index, pos = uleb(data, pos)
                    length, pos = uleb(data, pos)
                    name = data[pos : pos + length].decode("utf-8")
                    pos += length
                    if name.endswith(TARGET):
                        matches.append((index, name))
            pos = subsection_end
    if len(matches) != 1:
        raise ValueError(f"expected one function named *{TARGET}; found {len(matches)}")
    return matches[0]


def patch(data: bytes) -> tuple[bytes, str]:
    function_index, function_name = find_named_function(data)
    code_section = next((s for s in sections(data) if s[0] == 10), None)
    if code_section is None:
        raise ValueError("wasm code section is missing")
    _, _, payload, _ = code_section
    pos = payload
    count, pos = uleb(data, pos)
    code_index = function_index - imported_function_count(data)
    if not 0 <= code_index < count:
        raise ValueError(f"function index {function_index} has no code body")
    for index in range(count):
        body_size, body_start = uleb(data, pos)
        body_end = body_start + body_size
        if index == code_index:
            if body_size < 4:
                raise ValueError("target function body is unexpectedly short")
            # Local declaration vector is empty; i32.const 0 is Rust bool false.
            # NOPs preserve the original body size and all following wasm offsets.
            replacement = b"\x00\x41\x00" + b"\x01" * (body_size - 4) + b"\x0b"
            return data[:body_start] + replacement + data[body_end:], function_name
        pos = body_end
    raise ValueError("target function body was not found")


def main() -> None:
    parts = [PKG / f"{PREFIX}{i}" for i in range(1, PARTS + 1)]
    original = b"".join(path.read_bytes() for path in parts)
    updated, name = patch(original)
    if len(updated) != len(original):
        raise ValueError("patched wasm size changed unexpectedly")
    for i, path in enumerate(parts):
        start = i * PART_SIZE
        path.write_bytes(updated[start : start + PART_SIZE])
    print(f"Patched {name}: flat draws forced off for the browser build")
    print(f"WASM size unchanged: {len(updated):,} bytes; split into {PARTS} parts")


if __name__ == "__main__":
    main()
