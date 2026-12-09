"""Zipapp entry point: setup actions keep their old names, everything else is the member CLI."""

import sys

SETUP_ACTIONS = {"install", "register", "run", "mcp"}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] in SETUP_ACTIONS:
        from .client_setup import main as setup_main
        return setup_main()
    from .cli import main as cli_main
    return cli_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
