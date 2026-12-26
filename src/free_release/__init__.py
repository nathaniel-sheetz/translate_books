"""Releasing a finished book to the free channels.

``book_metadata.py`` writes what the book says about itself and builds the
free-library EPUB. This package takes that file public: the PDF made from it
(:mod:`pdf`), the GitHub release (:mod:`github`), the release lines of the
site's ``libro.toml`` (:mod:`site_page`) and the archive.org item
(:mod:`metadata`, :mod:`archive`). ``scripts/free_release.py`` is the CLI and
the ``free-release`` skill drives it.
"""
