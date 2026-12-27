"""Import `setUpModule` from here in a test file whose code looks into the default home folder, so that it finds an
empty one and never reads the logs of whoever runs the tests."""
import os
import tempfile
import unittest
from unittest import mock


def setUpModule():
    td = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(td.cleanup)
    env = mock.patch.dict(os.environ, {"HOME": td.name, "USERPROFILE": td.name})
    env.start()
    unittest.addModuleCleanup(env.stop)
    for name in ("TOKENBLAME_DIR", "XDG_DATA_HOME"):  # they lead to TokenBlame's own folder
        os.environ.pop(name, None)
