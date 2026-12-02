"""Versioned physical encodings of unchanged logical research JSON payloads.

Artifact members always name canonical *decoded* bytes. Encoding catalogues are
commit markers, published after their physical CAS object. No loose-file fallback
is allowed after a catalogue entry has committed. Readers never write indexes.
"""
from contextlib import contextmanager
from functools import lru_cache
import gzip
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import tempfile
import zlib

from .contracts import ResearchError, ResearchConflict, canonical, digest

PROTOCOL = 'gambit_research_evidence_gzip_v1'
CATALOG = 'storage/catalog/research_payload_encodings'
ACTIVATION = 'storage/catalog/research_payload_storage/activation.json'
CHUNK = 65536
MIN_BYTES = 64 * 1024
HEX = re.compile(r'[0-9a-f]{64}\Z')


def path(root, relative):
    root = Path(root).resolve()
    if Path(relative).is_absolute() or '..' in Path(relative).parts:
        raise ResearchError('Unsafe evidence path')
    target = root / relative
    if not target.is_relative_to(root) or any(p.is_symlink() for p in (target, *target.parents) if p.is_relative_to(root)):
        raise ResearchError('Unsafe evidence path')
    return target


def witness(p):
    s = p.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def strict_document(p):
    before = witness(p)
    with p.open('rb') as stream:
        data = stream.read(16385)
    if len(data) > 16384 or witness(p) != before:
        raise ResearchError('Evidence storage record exceeds bound or changed')
    def pairs(items):
        result = {}
        for k, v in items:
            if k in result: raise ResearchError('Duplicate evidence storage key')
            result[k] = v
        return result
    try:
        value = json.loads(data, object_pairs_hook=pairs,
                           parse_constant=lambda _: (_ for _ in ()).throw(ResearchError('Nonfinite JSON')))
        if data != canonical(value) + b'\n': raise ResearchError('Noncanonical evidence storage record')
    except (TypeError, ValueError) as exc:
        raise ResearchError('Invalid evidence storage record') from exc
    return value, before


def enabled(root):
    p = path(root, ACTIVATION)
    if not p.exists(): return False
    value, _ = strict_document(p)
    if value != {'protocol': PROTOCOL, 'minimum_decoded_bytes': MIN_BYTES, 'gzip_level': 6}:
        raise ResearchError('Unsupported evidence storage activation')
    return True


@lru_cache(maxsize=256)
def _encoded_key(key):
    # Called only for string keys <=256 characters: at most 384 KiB of encoded
    # characters plus bounded Python overhead. Pure escaping, never job state.
    return json.encoder.encode_basestring_ascii(key).encode('ascii')


def canonical_chunks(value):
    """Byte-identical to contracts.canonical, without a second full value tree.

    Floats remain .17g JSON *strings*. String escaping composes by character;
    chunking strings also bounds a single large string's encoder allocation.
    """
    kind = type(value)
    if kind is float:
        if not math.isfinite(value): raise ResearchError('Nonfinite research number')
        yield json.encoder.encode_basestring_ascii(format(value, '.17g')).encode('ascii')
    elif kind is str:
        if len(value) <= 4096:
            yield json.encoder.encode_basestring_ascii(value).encode('ascii')
        else:
            yield b'"'
            for at in range(0, len(value), 4096):
                yield json.encoder.encode_basestring_ascii(value[at:at+4096])[1:-1].encode('ascii')
            yield b'"'
    elif kind is int:
        yield str(value).encode('ascii')
    elif kind is bool:
        yield b'true' if value else b'false'
    elif kind is type(None):
        yield b'null'
    elif kind in (list, tuple):
        yield b'['
        for i, child in enumerate(value):
            if i: yield b','
            yield from canonical_chunks(child)
        yield b']'
    elif kind is dict:
        if any(type(k) is not str for k in value): raise ResearchError('Non-string key')
        yield b'{'
        for i, key in enumerate(sorted(value)):
            if i: yield b','
            if len(key) <= 256: yield _encoded_key(key)
            else: yield from canonical_chunks(key)
            yield b':'
            yield from canonical_chunks(value[key])
        yield b'}'
    else:
        raise ResearchError('Unsupported research value')


def member_identity(member):
    sha, size = member.get('blob_sha256'), member.get('byte_count')
    if not isinstance(sha, str) or not HEX.fullmatch(sha) or member.get('format') != 'json' or type(size) is not int or size < 1:
        raise ResearchError('Invalid logical evidence identity')
    return sha, size


class Payload:
    """One immutable resolution, guarded through verification and consumption."""
    def __init__(self, root, member):
        self.root = Path(root).resolve()
        self.sha, self.size = member_identity(member)
        self.catalog = path(root, f'{CATALOG}/{self.sha}.json')
        self.catalog_witness = None
        if self.catalog.exists():
            value, self.catalog_witness = strict_document(self.catalog)
            required = {'protocol', 'logical_sha256', 'decoded_bytes', 'physical', 'record_sha256'}
            if set(value) != required or value['protocol'] != PROTOCOL or value['logical_sha256'] != self.sha or value['decoded_bytes'] != self.size or type(value['decoded_bytes']) is not int or value['record_sha256'] != digest({k:v for k,v in value.items() if k != 'record_sha256'}):
                raise ResearchError('Evidence encoding identity mismatch')
            physical = value['physical']
            if set(physical) != {'blob_sha256', 'format', 'byte_count'} or physical['format'] != 'bin' or not isinstance(physical['blob_sha256'], str) or not HEX.fullmatch(physical['blob_sha256']) or type(physical['byte_count']) is not int or physical['byte_count'] < 1:
                raise ResearchError('Invalid physical evidence identity')
            self.encoded_sha, self.encoded_size = physical['blob_sha256'], physical['byte_count']
            self.file = path(root, f'storage/payloads/sha256/{self.encoded_sha[:2]}/{self.encoded_sha}.bin')
        else:
            self.encoded_sha, self.encoded_size = self.sha, self.size
            self.file = path(root, f'storage/payloads/sha256/{self.sha[:2]}/{self.sha}.json')
        self.file_witness = witness(self.file)
        if self.file_witness[2] != self.encoded_size: raise ResearchError('Physical evidence length mismatch')

    def unchanged(self):
        path(self.root, self.file.relative_to(self.root))
        path(self.root, self.catalog.relative_to(self.root))
        if witness(self.file) != self.file_witness or (witness(self.catalog) if self.catalog.exists() else None) != self.catalog_witness:
            raise ResearchError('Evidence representation changed during reading')

    def chunks(self, check=lambda: None):
        self.unchanged()
        physical = hashlib.sha256(); logical = hashlib.sha256(); size = 0; stored = 0
        decoder = zlib.decompressobj(31) if self.catalog_witness else None
        try:
            with self.file.open('rb') as stream:
                s = os.fstat(stream.fileno())
                if (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns) != self.file_witness:
                    raise ResearchError('Evidence changed before opening')
                while True:
                    check(); block = stream.read(CHUNK)
                    if not block: break
                    physical.update(block); stored += len(block)
                    if not decoder:
                        outputs = (block,)
                        for output in outputs:
                            size += len(output)
                            if size > self.size: raise ResearchError('Decoded evidence exceeds identity')
                            logical.update(output); yield output
                    else:
                        while block:
                            check(); output = decoder.decompress(block, CHUNK)
                            block = decoder.unconsumed_tail
                            if decoder.unused_data: raise ResearchError('Trailing or concatenated gzip evidence')
                            size += len(output)
                            if size > self.size: raise ResearchError('Decoded evidence exceeds identity')
                            logical.update(output)
                            if output: yield output
                if decoder and not decoder.eof: raise ResearchError('Truncated gzip evidence')
        except zlib.error as exc:
            raise ResearchError('Invalid gzip evidence') from exc
        if size != self.size or logical.hexdigest() != self.sha or stored != self.encoded_size or physical.hexdigest() != self.encoded_sha:
            raise ResearchError('Evidence checksum or size mismatch')
        self.unchanged()

    def verify(self, check=lambda: None):
        for _ in self.chunks(check): pass
        return self

    @contextmanager
    def open(self, check=lambda: None):
        # Verify before exposing any bytes. The second pass verifies the bytes
        # actually consumed, including a mutation between verification and use.
        self.verify(check)
        raw = _ChunkReader(self.chunks(check))
        with io.BufferedReader(raw, buffer_size=CHUNK) as stream:
            yield stream
            for _ in iter(lambda: stream.read(CHUNK), b''): pass

    @contextmanager
    def text(self, check=lambda: None):
        with self.open(check) as stream:
            text = io.TextIOWrapper(stream, encoding='utf-8')
            try: yield text
            finally: text.detach()

    def rows(self, check=lambda: None):
        from .evidence_json import rows
        with self.text(check) as stream:
            yield from rows(stream)

    def json(self, maximum=1024*1024):
        if self.size > maximum: raise ResearchError('Evidence JSON exceeds materialization bound')
        with self.open() as stream: return json.loads(stream.read(maximum+1))

    def closure(self):
        return [self.file] + ([self.catalog] if self.catalog_witness else [])


class _ChunkReader(io.RawIOBase):
    def __init__(self, chunks):
        self.chunks = iter(chunks); self.pending = b''
    def readable(self): return True
    def readinto(self, buffer):
        if not self.pending:
            self.pending = next(self.chunks, b'')
        n = min(len(buffer), len(self.pending))
        buffer[:n] = self.pending[:n]; self.pending = self.pending[n:]
        return n


def fsync_directory(p):
    fd = os.open(p, os.O_RDONLY)
    try: os.fsync(fd)
    finally: os.close(fd)


def durable_mkdir(root, directory):
    missing=[]; p=directory
    while not p.exists():
        path(root,p.relative_to(Path(root).resolve()));missing.append(p);p=p.parent
    for p in reversed(missing):
        p.mkdir(exist_ok=True);fsync_directory(p.parent)


def file_digest(p):
    h = hashlib.sha256(); size = 0; before = witness(p)
    with p.open('rb') as stream:
        for block in iter(lambda: stream.read(CHUNK), b''):
            h.update(block); size += len(block)
    if witness(p) != before: raise ResearchError('Evidence file changed')
    return h.hexdigest(), size


def install_file(root, source, sha, size, extension):
    target = path(root, f'storage/payloads/sha256/{sha[:2]}/{sha}.{extension}')
    durable_mkdir(root,target.parent)
    try: os.link(source, target)
    except FileExistsError:
        if file_digest(target) != (sha, size): raise ResearchConflict('Conflicting physical evidence')
    fsync_directory(target.parent)
    return target


def encode_file(root, raw, member, *, force=False):
    """Publish an encoding; never remove the source or any scientific record."""
    sha, size = member_identity(member)
    if file_digest(raw) != (sha, size): raise ResearchError('Source evidence mismatch')
    existing = path(root, f'{CATALOG}/{sha}.json')
    if existing.exists(): return Payload(root, member).verify()
    if not force and size < MIN_BYTES: return None
    directory = path(root, 'storage/temporary/research-evidence')
    durable_mkdir(root,directory)
    fd, name = tempfile.mkstemp(prefix='gzip-', suffix='.work', dir=directory)
    stage = Path(name)
    try:
        with os.fdopen(fd, 'wb') as out:
            with gzip.GzipFile(filename='', fileobj=out, mode='wb', compresslevel=6, mtime=0) as compressed, raw.open('rb') as stream:
                for block in iter(lambda: stream.read(CHUNK), b''): compressed.write(block)
            out.flush(); os.fsync(out.fileno())
        encoded_sha, encoded_size = file_digest(stage)
        # Allow a catalogue block plus a data block; avoid increasing allocated
        # space for small/incompressible content. Directory overhead is reported
        # separately by the benchmark and capacity inventory.
        if not force and ((encoded_size+4095)//4096+1)*4096 >= ((size+4095)//4096)*4096:
            stage.unlink(); return None
        # Independent byte-for-byte reconstruction before the commit marker.
        with gzip.open(stage, 'rb') as decoded, raw.open('rb') as original:
            while True:
                left, right = decoded.read(CHUNK), original.read(CHUNK)
                if left != right: raise ResearchError('Compression changed canonical evidence')
                if not left: break
        if file_digest(raw) != (sha, size): raise ResearchError('Source evidence changed during compression')
        install_file(root, stage, encoded_sha, encoded_size, 'bin')
        body = {'protocol': PROTOCOL, 'logical_sha256': sha, 'decoded_bytes': size,
                'physical': {'blob_sha256': encoded_sha, 'format': 'bin', 'byte_count': encoded_size}}
        body['record_sha256'] = digest(body)
        from .store import install_bytes
        durable_mkdir(root,existing.parent)
        install_bytes(existing, canonical(body)+b'\n')
        result = Payload(root, member).verify()
        stage.unlink(); fsync_directory(directory)
        return Payload(root, member).verify()
    except BaseException:
        # Retain interrupted/failed qualification or publication work. An orphan
        # CAS object is never a ready encoding without its catalogue marker.
        raise


def publish(root, role, value):
    directory = path(root, 'storage/temporary/research-evidence')
    durable_mkdir(root,directory)
    fd, name = tempfile.mkstemp(prefix='canonical-', suffix='.work', dir=directory)
    stage = Path(name); h = hashlib.sha256(); size = 0
    with os.fdopen(fd, 'wb') as out:
        buffer = bytearray()
        for piece in canonical_chunks(value):
            buffer.extend(piece)
            if len(buffer) >= CHUNK:
                out.write(buffer); h.update(buffer); size += len(buffer); buffer.clear()
        buffer.extend(b'\n'); out.write(buffer); h.update(buffer); size += len(buffer)
        out.flush(); os.fsync(out.fileno())
    sha = h.hexdigest()
    member = {'role': role, 'blob_sha256': sha, 'format': 'json', 'byte_count': size}
    loose = path(root, f'storage/payloads/sha256/{sha[:2]}/{sha}.json')
    catalog = path(root, f'{CATALOG}/{sha}.json')
    if catalog.exists():
        Payload(root, member).verify()
    elif loose.exists():
        if file_digest(loose) != (sha, size): raise ResearchConflict('Conflicting logical evidence')
    elif not enabled(root) or encode_file(root, stage, member) is None:
        install_file(root, stage, sha, size, 'json')
    stage.unlink(); fsync_directory(directory)
    return member
