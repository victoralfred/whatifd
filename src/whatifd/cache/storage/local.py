"""Keep the v1 cache on a local filesystem."""

from functools import lru_cache
from pathlib import Path

_SHARED_FILESYSTEMS = frozenset(
    {
        "nfs",
        "nfs4",
        "cifs",
        "smbfs",
        "smb3",
        "afpfs",
        "9p",
        "ceph",
        "glusterfs",
        "lustre",
        "gfs2",
        "ocfs2",
        "fuse.sshfs",
    }
)


class SharedCacheStorageError(OSError):
    """The cache is on a recognized network or clustered filesystem."""


@lru_cache(maxsize=128)
def require_local_cache(root: Path) -> None:
    if str(root).startswith("\\\\"):
        raise SharedCacheStorageError("The scorer cache requires a local filesystem.")
    try:
        import psutil
    except ImportError:
        return  # The Windows distribution omits this platform-specific dependency.
    path = root.resolve()
    mounts = (
        (len(mount.parts), item.fstype.lower())
        for item in psutil.disk_partitions(all=True)
        if path.is_relative_to(mount := Path(item.mountpoint))
    )
    _, filesystem = max(mounts, default=(0, ""))
    if filesystem in _SHARED_FILESYSTEMS or filesystem.startswith("fuse.glusterfs"):
        raise SharedCacheStorageError("The scorer cache requires a local filesystem.")
