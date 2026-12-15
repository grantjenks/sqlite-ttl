"""Sphinx configuration for SQLite TTL."""

import tomllib
from pathlib import Path

from docutils import nodes
from sphinx import addnodes
from sphinx.transforms import SphinxTransform

project = "SQLite TTL"
author = "Grant Jenks"
with (Path(__file__).resolve().parents[1] / "pyproject.toml").open("rb") as f:
    release = version = tomllib.load(f)["project"]["version"]

extensions = ["myst_parser"]
myst_heading_anchors = 3
myst_enable_extensions = ["tasklist"]
exclude_patterns = ["_build"]
html_theme = "gjtheme"
html_theme_options = {"project_docs": True}
html_baseurl = "https://grantjenks.com/docs/sqlite3ttl/"
html_sidebars = {}
html_static_path = ["_static"]
html_css_files = ["sqlite3ttl.css"]
html_show_sourcelink = False
html_copy_source = False


class IndexSections(SphinxTransform):
    """Index each heading without adding Sphinx markup to the Markdown."""

    default_priority = 800  # Before Sphinx collects index entries.

    def apply(self):
        for section in self.document.findall(nodes.section):
            title = section[0].astext().partition("(")[0].rstrip()
            entry = ("single", title, section["ids"][0], "", None)
            section.insert(1, addnodes.index(entries=[entry]))


def setup(app):
    app.add_transform(IndexSections)
