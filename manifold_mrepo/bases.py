# Copyright (C) 2026 Matthias Klumpp <matthias@tenstral.net>
#
# SPDX-License-Identifier: MPL-2.0

"""
The bases that images build on.

An image names the image it builds on, its base, and an SDK also the SDK of the
layer below it, its base SDK. We find them the way Manifold does: by component ID
and identity, and for an exact base, which SDKs have, also by version and revision.
"""

from collections import defaultdict

from manifold_mrepo.db import Image, ImageBase
from manifold_mrepo.versions import newest_first

# images may build on the cores and platforms of a different repository
_FOREIGN_KINDS = ('core', 'platform')


def is_checked(base: ImageBase) -> bool:
    """Whether the repository has to provide a base itself."""
    return base.kind not in _FOREIGN_KINDS


class BaseFinder:
    """Finds the bases of images among a set of images."""

    def __init__(self, images):
        self._images = defaultdict(list)
        for image in images:
            self._images[(image.architecture, image.component_id, image.identity)].append(image)

    def find(self, image, base: ImageBase):
        """Find the image that provides a base of an image, or None."""
        candidates = newest_first(self._images.get((image.architecture, base.component_id, base.identity), []))
        if base.exact:
            return next((c for c in candidates if (c.version, c.revision) == (base.version, base.revision)), None)
        # like clients, we prefer the version that the image was built on, and else take the newest one
        return next((c for c in candidates if c.version == base.version), candidates[0] if candidates else None)


def kept_images(images: list[Image], keep_versions: int) -> set[str]:
    """
    Find the images that the index keeps: of every component, the newest revision of
    each of its newest keep_versions versions, and every image that one of those builds
    on, recursively.

    :param images: all images of the index
    :return: the verity hashes of the kept images
    """
    groups = defaultdict(list)
    for image in images:
        groups[(image.channel, image.architecture, image.component_id)].append(image)

    pending = []
    for group in groups.values():
        newest_revisions = {}
        for image in newest_first(group):
            newest_revisions.setdefault(image.version, image)
        pending.extend(list(newest_revisions.values())[:keep_versions])

    kept = {image.verity_hash for image in pending}
    finder = BaseFinder(images)
    while pending:
        image = pending.pop()
        for base in image.bases:
            provider = finder.find(image, base)
            if provider is not None and provider.verity_hash not in kept:
                kept.add(provider.verity_hash)
                pending.append(provider)
    return kept


def find_dependents(images: list[Image], leaving: list[Image]) -> list[Image]:
    """
    Find the images that lose a base that the repository has to provide, when the
    leaving images leave the index.

    :param images: all images of the index, including the leaving ones
    """
    leaving_hashes = {image.verity_hash for image in leaving}
    staying = [image for image in images if image.verity_hash not in leaving_hashes]
    before, after = BaseFinder(images), BaseFinder(staying)
    return [
        image
        for image in staying
        if any(
            is_checked(base) and before.find(image, base) is not None and after.find(image, base) is None
            for base in image.bases
        )
    ]
