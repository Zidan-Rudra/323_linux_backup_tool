"""bksys-ng: a deduplicating, incremental Linux system backup tool.

A ground-up redesign of the original `bksys` shell script by jrebort
(https://github.com/Jrebort/Linux-System-BackupTool). It keeps the spirit of
the original -- a small command-line tool you can run from a live USB when the
graphical system is broken -- and replaces the one-tarball-per-day design with
a content-addressed snapshot repository.
"""

__version__ = "2.0.0"
__all__ = ["__version__"]
