"""Bounded JSON array parsing for exact stored evidence rows."""
import json
from .contracts import ResearchError


def rows(stream):
    """Incremental JSON array decoder; no full aligned sample in memory."""
    decoder = json.JSONDecoder(parse_constant=lambda _: (_ for _ in ()).throw(ValueError('Nonfinite JSON')))
    buffer = ''; eof = False
    def more():
        nonlocal buffer, eof
        chunk = stream.read(65536); eof = not chunk; buffer += chunk
        if len(buffer) > 1024 * 1024: raise ResearchError('Evidence row exceeds bound')
    def space():
        nonlocal buffer
        buffer = buffer.lstrip()
        while not buffer and not eof: more(); buffer = buffer.lstrip()
    space()
    if not buffer.startswith('['): raise ValueError('Expected array')
    buffer = buffer[1:]; space()
    if buffer.startswith(']'): buffer = buffer[1:]
    else:
        while True:
            while True:
                try: row, end = decoder.raw_decode(buffer); break
                except json.JSONDecodeError:
                    if eof: raise
                    more()
            if not isinstance(row, dict): raise ValueError('Expected evidence row')
            buffer = buffer[end:]; yield row; space()
            if buffer.startswith(']'): buffer = buffer[1:]; break
            if not buffer.startswith(','): raise ValueError('Expected separator')
            buffer = buffer[1:]; space()
    space()
    if buffer: raise ValueError('Trailing evidence bytes')

