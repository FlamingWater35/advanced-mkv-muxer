"""Termination of the external tools (mkvmerge / mkvpropedit) this app started."""

import signal

import psutil

from packages.ToolUpdates.AppSelfUpdate import is_update_process


def is_update_related_process(child) -> bool:
    try:
        if is_update_process(child.pid):
            return True
        name = (child.name() or "").lower()
    except (psutil.Error, AttributeError):
        return False
    # AppImage runtimes can fork the actual application; both carry the app
    # name.  They are the relaunched update, never a muxing tool.
    return name.startswith("advanced-mkv-muxer") or name.endswith(".appimage")


def kill_child_processes():
    """Terminate every child process of the application.

    Safe to call at any time: children that already exited or vanish meanwhile
    are ignored.
    """
    try:
        children = psutil.Process().children(recursive=True)
    except psutil.Error:
        return
    for child in children:
        try:
            # The update helper and the relaunched application were started as
            # children too; terminating them would abort the self-update.
            if is_update_related_process(child):
                continue
            child.send_signal(signal.SIGTERM)
        except psutil.Error:
            pass
