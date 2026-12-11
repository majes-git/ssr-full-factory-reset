"""Entry point used by ``python -m ssr_full_factory_reset`` and by the zipapp."""

import sys

from ssr_full_factory_reset.cli import main

if __name__ == "__main__":
    sys.exit(main())
