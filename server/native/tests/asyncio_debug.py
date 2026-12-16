import asyncio
import os
import sys


def configure_loop_debug() -> None:
    # IsolatedAsyncioTestCase forces a stack capture per database callback.
    # Use normal asyncio defaults for DB-heavy tests, retaining -X dev and PYTHONASYNCIODEBUG.
    asyncio.get_running_loop().set_debug(sys.flags.dev_mode or bool(os.getenv("PYTHONASYNCIODEBUG")))
