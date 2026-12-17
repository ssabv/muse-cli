import os
import unittest
from unittest.mock import patch

from muse_cli import extras


class InstallArgvTest(unittest.TestCase):
    def test_pip_install_uses_zh_cn_git_source(self):
        with patch.object(extras.importlib.util, "find_spec", return_value=object()), \
                patch.object(extras.sys, "executable", "/python"), \
                patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                extras.install_argv(),
                [
                    "/python", "-m", "pip", "install", "--quiet",
                    "muse-cli[voice] @ git+https://github.com/ssabv/muse-cli.git@zh-cn",
                ],
            )

    def test_uv_install_uses_zh_cn_git_source_and_honors_override(self):
        with patch.object(extras.importlib.util, "find_spec", return_value=None), \
                patch.object(extras.shutil, "which", return_value="/uv"), \
                patch.object(extras.sys, "executable", "/python"), \
                patch.dict(os.environ, {"MUSE_CLI_REPO": "https://example.test/muse.git@branch"}, clear=True):
            self.assertEqual(
                extras.install_argv(),
                [
                    "uv", "pip", "install", "--quiet", "--python", "/python",
                    "muse-cli[voice] @ git+https://example.test/muse.git@branch",
                ],
            )


if __name__ == "__main__":
    unittest.main()