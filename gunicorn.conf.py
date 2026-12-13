"""Compatibility with hosts that force `gunicorn run:app` (such as Ohoster).

The hook runs in the master before listeners and workers are created. Replacing
that process starts the complete Antarctic runner, including bots and worker.
"""

preload_app = False


def on_starting(server):
    from run import launch_from_gunicorn

    launch_from_gunicorn(server.cfg.address)
