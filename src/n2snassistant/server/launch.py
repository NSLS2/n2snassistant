"""`python -m n2snassistant.server.launch [--resolved] DIR CMD [ARG...]`: change to DIR
(creating it if needed, private to the user) and replace this process with
CMD. jupyter-server-proxy starts supervised processes in the Jupyter server's
own working directory, which is `/` on the Hub; bwopencode2 binds its working
directory read-write and refuses `/` and `$HOME`, so the sandbox has to start
in a project directory of its own. With --resolved, DIR must still be the
real path it was when it was checked."""

from __future__ import annotations

import os
import sys


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    resolved = argv[:1] == ["--resolved"]
    argv = argv[1:] if resolved else argv
    if len(argv) < 2:
        sys.stderr.write(
            "usage: python -m n2snassistant.server.launch [--resolved] DIR CMD [ARG...]\n"
        )
        return 2
    directory, cmd = os.path.expanduser(argv[0]), argv[1:]
    os.makedirs(directory, mode=0o700, exist_ok=True)
    os.chdir(directory)
    # A profile's directory was checked (inside the home, no dot-directory)
    # and resolved when it was chosen; anything that can write its parent,
    # the sandbox included, could since have replaced it with a symlink.
    if resolved and os.getcwd() != directory:
        sys.stderr.write(f"{directory} is now {os.getcwd()}; choose the profile again\n")
        return 1
    # The launcher needs none of the Jupyter server's own credentials
    # (JUPYTERHUB_API_TOKEN above all), whatever it passes into the sandbox.
    for name in [n for n in os.environ if n.startswith(("JUPYTERHUB_", "JPY_"))]:
        del os.environ[name]
    os.execvp(cmd[0], cmd)  # noqa: S606 (the command comes from the server's configuration)


if __name__ == "__main__":
    sys.exit(main())
