"""`python -m n2snassistant.server.launch DIR CMD [ARG...]`: change to DIR
(creating it if needed, private to the user) and replace this process with
CMD. jupyter-server-proxy starts supervised processes in the Jupyter server's
own working directory, which is `/` on the Hub; bwopencode2 binds its working
directory read-write and refuses `/` and `$HOME`, so the sandbox has to start
in a project directory of its own. DIR is a real path, resolved when it was
chosen, and must still be one."""

from __future__ import annotations

import os
import sys


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) < 2:
        sys.stderr.write("usage: python -m n2snassistant.server.launch DIR CMD [ARG...]\n")
        return 2
    directory, cmd = os.path.expanduser(argv[0]), argv[1:]
    os.makedirs(directory, mode=0o700, exist_ok=True)
    os.chdir(directory)
    # The directory (a profile's, or the site's default) was resolved when it
    # was chosen; anything that can write its parent, the sandbox included,
    # could since have replaced it with a symlink.
    if os.getcwd() != directory:
        sys.stderr.write(
            f"{directory} is reached through a symlink (it is {os.getcwd()}); remove the "
            "link, or give the real path (in the profile, or the site's opencode_cwd)\n"
        )
        return 1
    # The launcher needs none of the Jupyter server's own credentials
    # (JUPYTERHUB_API_TOKEN above all), whatever it passes into the sandbox.
    for name in [n for n in os.environ if n.startswith(("JUPYTERHUB_", "JPY_"))]:
        del os.environ[name]
    os.execvp(cmd[0], cmd)  # noqa: S606 (the command comes from the server's configuration)


if __name__ == "__main__":
    sys.exit(main())
