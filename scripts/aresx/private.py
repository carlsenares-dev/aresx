"""File operations inside the private job store. Never follow a label or metadata symlink."""
from contextlib import contextmanager
import os
import stat
import uuid


@contextmanager
def directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield fd
    finally:
        os.close(fd)


def metadata(path):
    with directory(path.parent) as parent:
        result = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
    if not stat.S_ISREG(result.st_mode):
        raise OSError(f"Expected a regular file at {path}")
    return result


def exists(path):
    try:
        metadata(path)
        return True
    except FileNotFoundError:
        return False


def open_file(path, mode, **kwargs):
    with directory(path.parent) as parent:
        return open_at(parent, path.name, mode, **kwargs)


def open_at(parent, name, mode, **kwargs):
    def opener(_, flags):
        fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=parent)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise OSError(f"Expected a regular file at {name}")
        return fd
    return open(name, mode, opener=opener, **kwargs)


def atomic(path, data):
    with directory(path.parent) as parent:
        atomic_at(parent, path.name, data)


def atomic_at(parent, target, data):
    try:
        mode = os.stat(target, dir_fd=parent, follow_symlinks=False).st_mode
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(mode):
            raise OSError(f"Expected a regular file at {target}")
    name = ".write-" + uuid.uuid4().hex
    fd = os.open(name, os.O_EXCL | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(name, target, src_dir_fd=parent, dst_dir_fd=parent)
    finally:
        try:
            os.unlink(name, dir_fd=parent)
        except FileNotFoundError:
            pass
