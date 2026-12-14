"""Which GitHub repository hosts releases (baked at build time).

Leave empty to use the default code repository. When the source repository is
private, set the CI variable ``RELEASE_REPO`` (e.g. ``owner/nanowin-releases``)
and the Windows workflow writes it here before building, so the packaged app
checks the public releases repo instead.
"""

RELEASES_REPO = ""

__all__ = ["RELEASES_REPO"]