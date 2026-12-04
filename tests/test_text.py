from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
SKIP = {".git", ".terraform", "__pycache__"}
ASCII_ONLY = (".github/workflows/*.yaml", "*.tf", "scripts/*.py", "tests/*.py", "docs/*.md", "README.md", "provision/*.sh")
# pictographs, dingbats, misc symbols and technical symbols, arrows, variation selector, joiner, keycap
PICTOGRAPH = re.compile("[\U0001F000-\U0001FAFF\u2190-\u21FF\u2300-\u23FF\u2460-\u24FF\u25A0-\u25FF\u2600-\u27BF\u2900-\u297F\u2B00-\u2BFF\uFE0F\u200D\u20E3]")


class NoEmojiTests(unittest.TestCase):
    def test_repository_text_has_no_emoji(self):
        found = []
        for path in sorted(ROOT.rglob("*")):
            if not path.is_file() or SKIP & set(path.relative_to(ROOT).parts):
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if PICTOGRAPH.search(line):
                    found.append("%s:%d" % (path.relative_to(ROOT), number))
        self.assertEqual(found, [])


class AsciiOnlyTests(unittest.TestCase):
    def test_workflows_terraform_scripts_tests_docs_and_provisioning_are_ascii(self):
        found = []
        for pattern in ASCII_ONLY:
            paths = sorted(ROOT.glob(pattern))
            self.assertTrue(paths, "nothing matches " + pattern + ", so the check would pass without looking")
            for path in paths:
                for number, line in enumerate(path.read_bytes().splitlines(), 1):
                    if not line.isascii():
                        found.append("%s:%d" % (path.relative_to(ROOT), number))
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
