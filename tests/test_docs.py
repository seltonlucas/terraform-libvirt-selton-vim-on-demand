import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
README = ROOT / "README.md"
DOCS = [README] + sorted((ROOT / "docs").glob("*.md"))
LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)\)")
REFERENCE = re.compile(r"\b(secrets|vars)\.([A-Za-z0-9_]+)")
AUTOMATIC = {"GITHUB_TOKEN"}


def load(name):
    document = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    if True in document:  # YAML 1.1 reads the key "on" as a boolean
        document["on"] = document.pop(True)
    return document


def slug(heading):
    text = re.sub(r"[^\w\s-]", "", heading.strip().lower())
    return re.sub(r"\s", "-", text)


def anchors(path):
    text = path.read_text(encoding="utf-8")
    found = {slug(match.group(1)) for match in re.finditer(r"^#{1,6}\s+(.*)$", text, re.M)}
    return found | set(re.findall(r'<a name="([^"]+)"', text))  # explicit anchors, as terraform-docs writes


def table_first_column(path, heading):
    """First cells of the table under a '## <heading>' section."""
    lines = path.read_text(encoding="utf-8").splitlines()
    start = lines.index("## " + heading) + 1
    cells = []
    for line in lines[start:]:
        if line.startswith("## "):
            break
        if line.startswith("|") and not set(line) <= set("|- "):
            cells.append(line.split("|")[1].strip())
    return cells[1:]  # drop the header row


class DocumentationTests(unittest.TestCase):
    def test_relative_links_and_anchors_resolve(self):
        for doc in DOCS:
            for target in LINK.findall(doc.read_text(encoding="utf-8")):
                if re.match(r"[a-z]+:", target):
                    continue
                name, _, anchor = target.replace("\\", "").partition("#")
                path = (doc.parent / name).resolve() if name else doc
                with self.subTest(doc=doc.name, link=target):
                    self.assertTrue(path.is_file(), "missing file")
                    if anchor:
                        self.assertTrue(anchor in anchors(path), "missing anchor in " + path.name)

    def test_every_secret_and_variable_a_workflow_reads_is_in_the_setup_guide(self):
        setup = (ROOT / "docs" / "setup.md").read_text(encoding="utf-8")
        used = set()
        for path in WORKFLOWS.glob("*.yaml"):
            used |= {name for _, name in REFERENCE.findall(path.read_text(encoding="utf-8"))}
        for name in sorted(used - AUTOMATIC):
            with self.subTest(name=name):
                self.assertTrue("`" + name + "`" in setup, name + " is read by a workflow but missing in docs/setup.md")

    def test_the_setup_guide_documents_no_secret_or_variable_that_no_workflow_reads(self):
        used = set()
        for path in WORKFLOWS.glob("*.yaml"):
            used |= {name for _, name in REFERENCE.findall(path.read_text(encoding="utf-8"))}
        for heading in ("Secrets", "Variables"):
            for cell in table_first_column(ROOT / "docs" / "setup.md", heading):
                for name in re.findall(r"`([A-Za-z0-9_]+)`", cell):
                    with self.subTest(name=name):
                        self.assertIn(name, used, name + " is documented in docs/setup.md but no workflow reads it")

    def test_every_input_is_documented_next_to_its_workflow(self):
        for workflow, doc in (("ondemand.yaml", "pipeline.md"), ("cleanup.yaml", "cleanup.md")):
            text = (ROOT / "docs" / doc).read_text(encoding="utf-8")
            for name in load(workflow)["on"]["workflow_dispatch"]["inputs"]:
                with self.subTest(workflow=workflow, input=name):
                    self.assertTrue("| `" + name + "` |" in text, name + " is an input of " + workflow + " but missing in docs/" + doc)

    def test_the_stage_table_lists_exactly_the_steps_of_the_pipeline(self):
        job = next(iter(load("ondemand.yaml")["jobs"].values()))
        steps = [step["name"] for step in job["steps"] if "name" in step]
        self.assertEqual(table_first_column(ROOT / "docs" / "pipeline.md", "Stages"), steps)

    def test_the_readme_names_every_workflow_by_its_title(self):
        text = README.read_text(encoding="utf-8")
        for path in sorted(WORKFLOWS.glob("*.yaml")):
            with self.subTest(workflow=path.name):
                self.assertIn(load(path.name)["name"], text)

    def test_the_generated_reference_block_is_present_once(self):
        text = README.read_text(encoding="utf-8")
        self.assertEqual(text.count("<!-- BEGIN_TF_DOCS -->"), 1)
        self.assertEqual(text.count("<!-- END_TF_DOCS -->"), 1)


if __name__ == "__main__":
    unittest.main()
