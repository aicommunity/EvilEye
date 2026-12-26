"""Sphinx build for the current Markdown guides."""

project = "EvilEye"
extensions = ["myst_parser"]
source_suffix = {".md": "markdown"}
exclude_patterns = ["history/**", "uml/**", "_build/**"]
html_theme = "sphinx_rtd_theme"
myst_heading_anchors = 3
