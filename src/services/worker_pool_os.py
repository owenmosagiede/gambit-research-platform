"""Fail-closed process confinement for an explicitly enabled local pool.

Publication RPC is an adapter, not a security boundary. Linux Landlock denies
content writes outside private staging; the required syscall filter also denies
metadata changes and cross-process or namespace escape operations. The service
migration masks credentials. Workers inherit no writable authority descriptors.
"""
import ctypes
import errno
import os
from pathlib import Path
import platform
import resource
import sys


class ContainmentUnavailable(RuntimeError):
    pass


WRITE_ACCESS = sum(1 << bit for bit in (1, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14))
CREATE_RULESET, ADD_RULE, RESTRICT_SELF = 444, 445, 446


def numeric_environment(environment):
    """One numerical thread per process, fixed before any numerical import."""
    return dict(environment, OPENBLAS_NUM_THREADS='1', OMP_NUM_THREADS='1',
                MKL_NUM_THREADS='1', BLIS_NUM_THREADS='1', NUMEXPR_NUM_THREADS='1',
                VECLIB_MAXIMUM_THREADS='1', PYTHONDONTWRITEBYTECODE='1')


def worker_environment(environment, *, source, staging):
    # No broker tokens, credentials, SSH agents or service auth variables cross
    # into an untrusted scientific process. Scientific storage modes are exact.
    allowed = ('PATH', 'LANG', 'LC_ALL', 'LC_CTYPE', 'TZ', 'GAMBIT_SHARED_INPUTS_DIR',
               'GAMBIT_FX_LINEAGE_STORAGE', 'GAMBIT_ISOLATED_TEST')
    value = {key: environment[key] for key in allowed if key in environment}
    return numeric_environment(dict(value, PYTHONPATH=str(source), TMPDIR=str(staging)))


def process_identity(pid=None):
    pid = os.getpid() if pid is None else int(pid)
    if sys.platform != 'linux':
        raise ContainmentUnavailable('The worker pool requires qualified Linux process identities')
    fields = Path('/proc', str(pid), 'stat').read_text().rsplit(')', 1)[1].split()
    return {'pid': pid, 'start_ticks': int(fields[19]),
            'host_boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip()}


def same_process(identity):
    try:
        return process_identity(identity['pid']) == identity
    except (OSError, ValueError, KeyError):
        return False


def deny_metadata_changes():
    """Close metadata/cross-process paths that Landlock does not mediate.

    A proposal is created with its birth permissions, so the scientific worker
    never needs chmod/chown/timestamp/xattr mutation, even within private output.
    The trusted coordinator remains outside this filter and performs final mode
    installation. Missing runtime support fails before scientific code imports.
    """
    machine = platform.machine().lower()
    if sys.platform != 'linux' or machine not in ('x86_64', 'amd64', 'aarch64', 'arm64'):
        raise ContainmentUnavailable('Qualified x86-64/ARM64 Linux seccomp is required')
    try: lib = ctypes.CDLL('libseccomp.so.2', use_errno=True)
    except OSError as exc:
        raise ContainmentUnavailable('The reviewed libseccomp2 runtime is required') from exc
    lib.seccomp_init.argtypes = [ctypes.c_uint32]; lib.seccomp_init.restype = ctypes.c_void_p
    lib.seccomp_release.argtypes = [ctypes.c_void_p]
    lib.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]; lib.seccomp_syscall_resolve_name.restype = ctypes.c_int
    lib.seccomp_rule_add.restype = ctypes.c_int
    lib.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    lib.seccomp_attr_set.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_uint32]
    lib.seccomp_load.argtypes = [ctypes.c_void_p]; lib.seccomp_load.restype = ctypes.c_int
    lib.seccomp_arch_native.argtypes = []; lib.seccomp_arch_native.restype = ctypes.c_uint32
    architecture = 0xc000003e if machine in ('x86_64', 'amd64') else 0xc00000b7
    if ctypes.sizeof(ctypes.c_void_p) != 8 or lib.seccomp_arch_native() != architecture:
        raise ContainmentUnavailable('The native syscall ABI differs from its qualified 64-bit architecture')
    context = lib.seccomp_init(0x7fff0000)  # SCMP_ACT_ALLOW
    if not context: raise ContainmentUnavailable('Could not allocate syscall policy')
    denied = (
        'chmod', 'fchmod', 'fchmodat', 'fchmodat2', 'chown', 'fchown', 'lchown', 'fchownat',
        'utime', 'utimes', 'futimesat', 'utimensat', 'utimensat_time64',
        'setxattr', 'lsetxattr', 'fsetxattr', 'removexattr', 'lremovexattr', 'fremovexattr',
        'setxattrat', 'removexattrat', 'mount', 'umount', 'umount2', 'pivot_root',
        'chroot', 'setns', 'unshare', 'fsopen', 'fsconfig', 'fsmount', 'move_mount', 'open_tree',
        'mount_setattr', 'open_tree_attr', 'file_setattr', 'fchroot', 'lsm_set_self_attr',
        'io_uring_setup', 'io_uring_enter', 'io_uring_register', 'ptrace',
        'process_vm_writev', 'process_vm_readv', 'pidfd_getfd', 'pidfd_send_signal',
        'process_madvise', 'process_mrelease',
        'kill', 'tkill', 'tgkill', 'rt_sigqueueinfo', 'rt_tgsigqueueinfo', 'reboot',
        'kexec_load', 'kexec_file_load', 'bpf', 'userfaultfd', 'fanotify_init', 'fanotify_mark',
        'add_key', 'request_key', 'keyctl', 'execve', 'execveat', 'fork', 'vfork', 'personality')
    # New syscalls must not escape an older libseccomp name table. These generic
    # Linux numbers are identical on both qualified 64-bit architectures.
    fallback = {'fchmodat2': 452, 'setxattrat': 463, 'removexattrat': 466,
                'open_tree_attr': 467, 'file_setattr': 469, 'fchroot': 472,
                'lsm_set_self_attr': 460, 'process_madvise': 440, 'process_mrelease': 448}
    absent = {'umount', 'utimensat_time64'}
    if architecture == 0xc00000b7:
        absent |= {'chmod', 'chown', 'lchown', 'utime', 'utimes', 'futimesat', 'fork', 'vfork'}
    added = []
    try:
        for attribute, value in ((2, 0x80000000), (3, 1), (4, 1)):
            if lib.seccomp_attr_set(context, attribute, value):
                raise ContainmentUnavailable('Could not enforce syscall architecture/thread policy')
        for name in denied:
            number = lib.seccomp_syscall_resolve_name(name.encode())
            if number < 0:
                number = fallback.get(name)
                if number is None:
                    if name in absent: continue
                    raise ContainmentUnavailable('Required syscall is unknown to libseccomp: ' + name)
            if lib.seccomp_rule_add(context, 0x00050000 | errno.EPERM, number, 0):
                raise ContainmentUnavailable('Could not deny worker syscall ' + name)
            added.append(name)
        class Comparison(ctypes.Structure):
            _fields_ = [('arg', ctypes.c_uint), ('op', ctypes.c_uint),
                        ('datum_a', ctypes.c_uint64), ('datum_b', ctypes.c_uint64)]
        # clone3's pointer-based flags cannot be inspected by classic seccomp.
        # ENOSYS makes libc pthreads fall back to clone; only CLONE_THREAD with
        # no namespace creation survives that fallback.
        if lib.seccomp_rule_add(context, 0x00050000 | errno.ENOSYS, 435, 0):
            raise ContainmentUnavailable('Could not restrict clone3 namespace aliases')
        clone = lib.seccomp_syscall_resolve_name(b'clone')
        if clone < 0 or lib.seccomp_rule_add(context, 0x00050000 | errno.EPERM, clone, 1,
                                             Comparison(0, 7, 0x00010000, 0)):
            raise ContainmentUnavailable('Could not restrict worker process creation')
        for flag in (0x00020000, 0x02000000, 0x04000000, 0x08000000, 0x10000000, 0x20000000, 0x40000000, 0x00000080):
            if lib.seccomp_rule_add(context, 0x00050000 | errno.EPERM, clone, 1, Comparison(0, 7, flag, flag)):
                raise ContainmentUnavailable('Could not deny worker namespace creation')
        # A worker may inspect/change its own already-hard-capped limits, never
        # those of the same-UID coordinator; its only sockets are local RPC.
        # Python socket timeouts use FIONBIO. Linux handles this exact request
        # before driver dispatch: it toggles only this descriptor's O_NONBLOCK,
        # never an inode flag/mode/owner/timestamp. Every other ioctl is denied.
        for name, argument, allowed in (('prlimit64', 0, 0), ('socket', 0, 1), ('socketpair', 0, 1),
                                        ('ioctl', 1, 0x5421)):
            number = lib.seccomp_syscall_resolve_name(name.encode())
            if number < 0 or lib.seccomp_rule_add(context, 0x00050000 | errno.EPERM, number, 1,
                                                  Comparison(argument, 1, allowed, 0)):
                raise ContainmentUnavailable('Could not enforce worker process/network scope')
        if lib.seccomp_load(context): raise ContainmentUnavailable('Could not install worker syscall policy')
    finally: lib.seccomp_release(context)
    return {'mechanism': 'libseccomp2', 'architectures': [machine], 'denied_syscalls': sorted(added),
            'native_architecture': architecture, 'metadata_mutation_allowed': False,
            'nonlocal_sockets_allowed': False, 'process_creation_allowed': False,
            'new_threads_inherit_policy': True, 'allowed_ioctl_requests': [0x5421]}


def confine_writes(staging, *, memory_bytes=None):
    if sys.platform != 'linux':
        raise ContainmentUnavailable('Pool workers require Linux Landlock; no unconfined fallback exists')
    staging = Path(staging).absolute()
    if not staging.is_dir() or any(path.is_symlink() for path in (staging, *staging.parents)):
        raise ContainmentUnavailable('Worker staging must be an existing confined directory')
    info = staging.stat()
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ContainmentUnavailable('Worker staging must be private to its process account')
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long

    def call(number, *arguments):
        result = libc.syscall(number, *arguments)
        if result < 0:
            code = ctypes.get_errno()
            raise ContainmentUnavailable('Linux write confinement failed: ' + os.strerror(code))
        return result

    abi = call(CREATE_RULESET, ctypes.c_void_p(), ctypes.c_size_t(0), ctypes.c_uint(1))
    if abi < 3:
        raise ContainmentUnavailable('Landlock ABI 3 or newer is required to deny truncation')

    class Ruleset(ctypes.Structure):
        _fields_ = [('handled_access_fs', ctypes.c_uint64)]

    class PathRule(ctypes.Structure):
        _pack_ = 1
        _fields_ = [('allowed_access', ctypes.c_uint64), ('parent_fd', ctypes.c_int32)]

    rules = Ruleset(WRITE_ACCESS)
    descriptor = call(CREATE_RULESET, ctypes.byref(rules), ctypes.c_size_t(ctypes.sizeof(rules)), ctypes.c_uint(0))
    directory = os.open(staging, os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        rule = PathRule(WRITE_ACCESS, directory)
        call(ADD_RULE, descriptor, ctypes.c_uint(1), ctypes.byref(rule), ctypes.c_uint(0))
        if libc.prctl(38, 1, 0, 0, 0):
            raise ContainmentUnavailable('NoNewPrivileges could not be enforced')
        call(RESTRICT_SELF, descriptor, ctypes.c_uint(0))
    finally:
        os.close(directory)
        os.close(descriptor)
    if memory_bytes is not None:
        if type(memory_bytes) is not int or memory_bytes <= 0:
            raise ContainmentUnavailable('Worker memory limit must be positive')
        # Address-space exhaustion fails the task; no row/sample truncation.
        # RSS/native-allocation limits also require the deployment's cgroup plan.
        resource.setrlimit(resource.RLIMIT_AS, (memory_bytes, memory_bytes))
    metadata = deny_metadata_changes()
    return {'version': 1, 'mechanism': 'linux_landlock', 'abi': abi,
            'private_staging': str(staging), 'authority_writable': False,
            'address_space_limit_bytes': memory_bytes, 'syscall_policy': metadata}
