"""Pre/post backup hooks.

Typical uses: dump databases before the backup (pg_dumpall, mysqldump) so a
consistent copy is captured, or send a notification afterwards. Hooks run
through /bin/sh with these environment variables:

    BKSYS_EVENT      pre_backup | post_backup | on_failure
    BKSYS_SET        backup set name
    BKSYS_SOURCE     backup source directory
    BKSYS_REPO       repository path
    BKSYS_SNAPSHOT   snapshot id (post_backup only)
    BKSYS_STATUS     success | warnings | failed
    BKSYS_ERROR      error message (on_failure only)
"""

from __future__ import annotations

import logging
import os
import subprocess
from typing import Dict

from .errors import HookError

log = logging.getLogger("bksys")


def run_hook(event: str, command: str, env: Dict[str, str], timeout: int) -> None:
    if not command:
        return
    full_env = dict(os.environ)
    full_env.update({k: str(v) for k, v in env.items()})
    full_env["BKSYS_EVENT"] = event
    log.info("running %s hook: %s", event, command)
    try:
        proc = subprocess.run(["/bin/sh", "-c", command], env=full_env, timeout=timeout,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=False)
    except subprocess.TimeoutExpired:
        raise HookError("%s hook timed out after %ds" % (event, timeout)) from None
    except OSError as exc:
        raise HookError("%s hook could not be started: %s" % (event, exc)) from None
    output = proc.stdout.decode("utf-8", "replace").strip()
    for line in output.splitlines()[-50:]:
        log.info("[%s] %s", event, line)
    if proc.returncode != 0:
        raise HookError("%s hook exited with status %d" % (event, proc.returncode))
