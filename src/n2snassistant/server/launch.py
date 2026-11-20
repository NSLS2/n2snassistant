"""`python -m n2snassistant.server.launch DIR CMD [ARG...]`: change to DIR
(creating it if needed, private to the user) and replace this process with
CMD. jupyter-server-proxy starts supervised processes in the Jupyter server's
own working directory, which is `/` on the Hub; bwopencode2 binds its working
directory read-write and refuses `/` and `$HOME`, so the sandbox has to start
in a project directory of its own."""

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
    os.execvp(cmd[0], cmd)  # noqa: S606 (the command comes from the server's configuration)


if __name__ == "__main__":
    sys.exit(main())
