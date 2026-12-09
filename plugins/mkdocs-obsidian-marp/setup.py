from setuptools import find_packages, setup

setup(
    name="mkdocs-obsidian-marp",
    version="0.1.0",
    description="MkDocs plugin for syncing Obsidian folders and embedding Marp HTML slides",
    packages=find_packages(),
    install_requires=["mkdocs>=1.1"],
    entry_points={
        "mkdocs.plugins": [
            "obsidian-marp = mkdocs_obsidian_marp.plugin:ObsidianMarpPlugin",
        ]
    },
)

