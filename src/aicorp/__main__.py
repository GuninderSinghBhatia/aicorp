"""`python -m aicorp ...`: the same CLI as the `aicorp` command. The desktop app starts its
server this way, with the bundled Python and no aicorp.exe launcher."""

import sys

from aicorp.cli import main

sys.exit(main())
