import os


def open_private(path, mode="w"):
    # os.open with the mode argument sets permissions at creation time, so the
    # file is never briefly world-readable the way chmod-after-write leaves it.
    # O_TRUNC because callers rewrite the whole file. Mode is still masked by
    # the umask and doesn't tighten an existing file, so callers also chmod
    # after writing.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    return os.fdopen(fd, mode)
