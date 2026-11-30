# Copyright (C) 2026 Matthias Klumpp <matthias@tenstral.net>
#
# SPDX-License-Identifier: MPL-2.0


"""
Cleaning up the repository.

Importing only adds images and publishing only writes the indices. The cleanup
action actually delete stuff that was scheduled for removal: Images that the index
no longer has to list, images whose grace period is over, and the files that no image
needs any more. Cleanup can run whenever there is time for it, it holds the lock
of the repository, so nothing is imported or published meanwhile.
"""

import os
import json
from pathlib import Path
from datetime import datetime, timedelta
from dataclasses import field, dataclass

from sqlalchemy import select

from manifold_mrepo.db import PUBLISH_STATE_ID, Image, PublishState, utcnow
from manifold_mrepo.repo import Repository
from manifold_mrepo.bases import kept_images
from manifold_mrepo.layout import POOL_DIR, ROOT_INDEX_NAME
from manifold_mrepo.external import is_external, check_external_images
from manifold_mrepo.utils.files import zstd_decompress


@dataclass
class CleanupResult:
    """What a cleanup did."""

    # images that leave the index with the next publication, as they are neither among the newest
    # nor a base of those, see kept_images()
    retired: list[str] = field(default_factory=list)
    # images that were removed from the database, as their grace period was over
    deleted: list[str] = field(default_factory=list)
    # the number of files that were removed from the public tree
    removed_files: int = 0


def apply_retention(repo: Repository, session, now: datetime) -> list[str]:
    """
    Prune the index: the images that kept_images() does not keep are removed. Importing
    only adds images, so this is where a new revision replaces the old one, once no
    kept image has the old one as its base any more.
    """
    active = session.scalars(select(Image).where(Image.removed_at.is_(None))).all()
    kept = kept_images(active, repo.config.keep_versions)
    retired = []
    for image in active:
        if image.verity_hash in kept:
            continue
        image.removed_at = now
        repo.db.mark_dirty(session)
        retired.append(image.describe())
    return retired


def forget_expired_images(repo: Repository, session, now: datetime) -> list[str]:
    """Remove the images whose grace period is over from the database."""
    expired_before = now - timedelta(days=repo.config.grace_days)
    state = session.get(PublishState, PUBLISH_STATE_ID)
    if state is not None:
        # the grace period starts when a publication drops an image from the index, which sets
        # removed_at to its date; an image removed after the last publication is still listed
        expired_before = min(expired_before, state.date)
    deleted = []
    for image in session.scalars(select(Image).where(Image.removed_at <= expired_before)):
        deleted.append(image.describe())
        session.delete(image)
    return deleted


def _published_prefixes(repo: Repository) -> dict[str, str | None]:
    """The image URL prefix of every channel, as the published root index names it."""
    try:
        root = json.loads(zstd_decompress(repo.public_path(ROOT_INDEX_NAME).read_bytes()))
    except FileNotFoundError:
        return {}
    return {name: channel.get('image-url-prefix') for name, channel in root['channels'].items()}


def _used_locations(repo: Repository, session) -> set[str]:
    """The locations of the files that the images of the database need in the public tree."""
    prefixes = _published_prefixes(repo)
    used = set()
    for image in session.scalars(select(Image)):
        used.add(image.manifest_location)
        used.update(catalog_file.location for catalog_file in image.catalog_files)
        # clients with the published index find an image of the index at its URL, if that index
        # names the prefix we found it at; a removed image keeps the zchunk file it still has
        channel = repo.config.channels[image.channel]
        omitted = (
            channel.omit_local_images
            and image.is_active
            and is_external(channel, image)
            and prefixes.get(channel.name) == channel.image_url_prefix
        )
        if not omitted:
            used.add(image.zck_location)
    return used


def remove_unused_files(repo: Repository, session) -> int:
    """
    Remove the files from the pool and the media directories that no image of the
    database needs, along with the directories that are left empty.

    :return: the number of removed files
    """
    used = _used_locations(repo, session)
    public_dir = repo.config.public_dir
    roots = [
        public_dir / POOL_DIR,
        *(path for name in repo.config.channels for path in (public_dir / name).glob('*/media')),
    ]
    removed = 0
    for root in roots:
        for dirpath, _, filenames in os.walk(root, topdown=False):
            for name in filenames:
                path = Path(dirpath, name)
                if path.relative_to(public_dir).as_posix() not in used:
                    path.unlink()
                    removed += 1
            if not os.listdir(dirpath):
                os.rmdir(dirpath)
    return removed


def cleanup(repo: Repository, *, recheck_external: bool = False) -> CleanupResult:
    """
    Retire the images that the index does not have to keep, forget the images whose
    grace period is over, and remove the files that are not needed any more. Retired
    images leave the index with the next publication.
    """
    repo.check_public_dir()
    result = CleanupResult()
    now = utcnow()
    with repo.db.session() as session:
        check_external_images(repo, session, recheck=recheck_external)
        result.retired = apply_retention(repo, session, now)
        result.deleted = forget_expired_images(repo, session, now)
    # the files only go once the database no longer lists them
    with repo.db.session() as session:
        result.removed_files = remove_unused_files(repo, session)
    return result
