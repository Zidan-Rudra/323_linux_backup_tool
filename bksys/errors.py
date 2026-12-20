"""Exception hierarchy. Every error the CLI expects to report cleanly is a BksysError."""


class BksysError(Exception):
    """Base class for all expected, user-facing errors."""

    exit_code = 1


class ConfigError(BksysError):
    """The configuration file is missing, unreadable or invalid."""


class RepositoryError(BksysError):
    """The repository does not exist, has the wrong format, or is damaged."""


class ObjectNotFound(RepositoryError):
    def __init__(self, oid):
        super().__init__("object %s is missing from the repository" % oid)
        self.oid = oid


class CorruptObject(RepositoryError):
    def __init__(self, oid, reason):
        super().__init__("object %s is corrupt: %s" % (oid, reason))
        self.oid = oid
        self.reason = reason


class SnapshotNotFound(BksysError):
    pass


class LockError(BksysError):
    """Another bksys process holds the repository lock."""

    exit_code = 4


class HookError(BksysError):
    pass


class RestoreAborted(BksysError):
    exit_code = 5
