"""docs/pipeline.md says which scripts are steps, libraries and auxiliary tools, and the code agrees with it."""
import ast
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "pipeline.md"
STEMS = sorted(path.stem for path in (ROOT / "scripts").glob("*.py") if path.stem != "__init__")


def imported_scripts(stem):
    """The scripts that one script imports with a relative import."""
    tree = ast.parse((ROOT / "scripts" / (stem + ".py")).read_text(encoding="utf-8"))
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 1:
            found.update([alias.name for alias in node.names] if node.module is None else [node.module])
    return found & set(STEMS)


def roles_in_the_code():
    """Step: a workflow runs it. Library: a step imports it, directly or through another. Auxiliary: neither."""
    workflows = "\n".join(path.read_text(encoding="utf-8") for path in sorted((ROOT / ".github" / "workflows").glob("*.yaml")))
    steps = {stem for stem in STEMS if re.search(r"scripts[./]%s\b" % stem, workflows)}
    reached, pending = set(steps), list(steps)
    while pending:
        for name in imported_scripts(pending.pop()):
            if name not in reached:
                reached.add(name)
                pending.append(name)
    return {stem: "Step" if stem in steps else "Library" if stem in reached else "Auxiliary" for stem in STEMS}


def rows_in_the_doc():
    """(script, role) for each row of the table in the Scripts section, or None when there is no such section."""
    section = re.search(r"^## Scripts\n(.*?)(?=^## |\Z)", DOC.read_text(encoding="utf-8"), re.M | re.S)
    if section is None:
        return None
    return [match.groups() for match in re.finditer(r"^\| `(odim_[a-z_]+)\.py` \| (\w+) \|", section.group(1), re.M)]


class ScriptRolesTests(unittest.TestCase):

    def test_the_classification_finds_all_three_roles(self):
        roles = roles_in_the_code()
        self.assertEqual(sorted(set(roles.values())), ["Auxiliary", "Library", "Step"])
        self.assertEqual((roles["odim_ci"], roles["odim_reaper"], roles["odim_context"]), ("Step", "Step", "Library"))
        self.assertEqual((roles["odim_experiment"], roles["odim_events"], roles["odim_mqtt"]), ("Auxiliary",) * 3)

    def test_the_pipeline_doc_has_a_scripts_section(self):
        self.assertIsNotNone(rows_in_the_doc(), "docs/pipeline.md has no Scripts section")

    def test_every_script_has_exactly_one_row(self):
        self.assertEqual(sorted(stem for stem, _ in rows_in_the_doc() or []), STEMS)

    def test_the_roles_in_the_doc_are_the_codes(self):
        self.assertEqual(dict(rows_in_the_doc() or []), roles_in_the_code())


if __name__ == "__main__":
    unittest.main()
