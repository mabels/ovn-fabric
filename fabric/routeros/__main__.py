"""`python3 -m fabric.routeros` is `python3 -m fabric routeros`."""

import sys

from ..__main__ import main

sys.argv[1:1] = ["routeros"]
raise SystemExit(main())
