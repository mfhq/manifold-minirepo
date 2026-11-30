# Copyright (C) 2026 Matthias Klumpp <matthias@tenstral.net>
#
# SPDX-License-Identifier: MPL-2.0

"""
Images that are served from somewhere else, like the release assets of a
GitHub project.

A channel can name a URL prefix where clients look for images first, by their
file names. We only rely on such a copy once we found the same file there: of
the same size, and with the same zchunk header, whose checksum covers the
digest of every chunk.
"""

import os
import logging
import urllib.error
import urllib.request
from pathlib import Path
from dataclasses import dataclass

from sqlalchemy import select

from manifold_mrepo import __version__
from manifold_mrepo.db import Image
from manifold_mrepo.repo import Repository
from manifold_mrepo.bases import kept_images
from manifold_mrepo.config import ChannelConfig
from manifold_mrepo.bindings import GLib, Manifold

log = logging.getLogger(__name__)

USER_AGENT = 'manifold-mrepo/{}'.format(__version__)
TIMEOUT_SECONDS = 30


def external_image_url(prefix: str, image: Image) -> str:
    """The URL of an image below the image URL prefix of its channel, the way clients build it."""
    return '{}/{}'.format(prefix, image.zck_name)


class _HttpsRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follows redirects to https URLs only, as clients do."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith('https://'):
            raise urllib.error.URLError('{} redirects to {}, which is not an https URL'.format(req.full_url, newurl))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _open(url: str, method: str = 'GET', headers: dict | None = None):
    # we make an opener for each request, as its https handler loads the trusted certificates only
    # once, when it is created, and we want to pick up changes of $SSL_CERT_FILE (the tests set it)
    opener = urllib.request.build_opener(_HttpsRedirectHandler)
    request = urllib.request.Request(url, method=method, headers={'User-Agent': USER_AGENT, **(headers or {})})
    return opener.open(request, timeout=TIMEOUT_SECONDS)


def find_external_image(repo: Repository, url: str, image: Image) -> bool:
    """Check whether a URL serves the zchunk file of an image, by its size and zchunk header."""
    try:
        # hosts like GitHub redirect to a temporary location, which we send the range request to
        with _open(url, 'HEAD') as response:
            length = response.headers.get('Content-Length')
            location = response.geturl()
        if length is None or int(length) != image.zck_size:
            log.debug('%s does not have the size of %s', url, image.zck_name)
            return False

        headers = {'Range': 'bytes=0-{}'.format(image.zck_header_size - 1)}
        with _open(location, headers=headers) as response:
            header = response.read(image.zck_header_size)
    except (OSError, ValueError) as e:
        log.debug('Unable to check %s: %s', url, e)
        return False
    if len(header) != image.zck_header_size:
        return False

    # let zchunk parse the header and compute its checksum, the same way the importer recorded zck_header_sha256
    header_path = repo.tmp_dir / ('header-' + image.verity_hash)
    header_path.write_bytes(header)
    fd = os.open(header_path, os.O_RDONLY | os.O_CLOEXEC)
    try:
        _, header_size, header_sha256 = Manifold.zchunk_read_header(fd)
    except GLib.Error as e:
        log.debug('%s does not start with a valid zchunk header: %s', url, e.message)
        return False
    finally:
        os.close(fd)
        header_path.unlink(missing_ok=True)

    return header_size == image.zck_header_size and header_sha256 == image.zck_header_sha256


def is_external(channel: ChannelConfig, image: Image) -> bool:
    """
    Check whether clients find an image at its external URL. An image of the index
    has to be there below the current image URL prefix. A removed image is only
    downloaded by clients with an older index, which named the prefix we found it at.
    """
    if not image.is_active:
        return image.external_url is not None
    return channel.image_url_prefix is not None and image.external_url == external_image_url(
        channel.image_url_prefix, image
    )


def check_external_images(repo: Repository, session, *, recheck: bool = False) -> None:
    """
    Look for the active images of every channel with an image URL prefix at their
    URL there. An image that was found at its current URL is not checked again,
    unless recheck is set, or the next publication would leave out its zchunk file,
    which can not be undone.
    """
    for channel in repo.config.channels.values():
        if channel.image_url_prefix is None:
            continue
        images = session.scalars(select(Image).where(Image.channel == channel.name, Image.removed_at.is_(None)))
        for image in images:
            url = external_image_url(channel.image_url_prefix, image)
            to_omit = channel.omit_local_images and repo.public_path(image.zck_location).exists()
            if not recheck and not to_omit and image.external_url == url:
                continue
            found_url = url if find_external_image(repo, url, image) else None
            if found_url == image.external_url:
                continue
            if found_url is not None:
                log.info('Found %s at %s', image.zck_name, url)
            elif image.external_url is not None:
                log.warning('%s was not found at %s', image.zck_name, url)
            image.external_url = found_url
            # whether the image is found decides whether its zchunk file is in the public tree
            if channel.omit_local_images:
                repo.db.mark_dirty(session)


@dataclass
class ExternalImage:
    """An image of a channel with an image URL prefix, and its URL there."""

    image: Image
    url: str
    # the zchunk file in the public tree, which publications leave out once the image was found
    # at its URL, if the channel omits local images
    path: Path


def _external_images(repo: Repository, session, *, pending: bool) -> list[ExternalImage]:
    found = []
    for channel in repo.config.channels.values():
        if channel.image_url_prefix is None:
            continue
        query = select(Image).where(Image.channel == channel.name)
        if pending:
            query = query.where(Image.removed_at.is_(None), Image.external_url.is_(None))
        for image in session.scalars(query.order_by(Image.component_id, Image.version, Image.revision)):
            url = external_image_url(channel.image_url_prefix, image)
            # clients with an older index download a removed image from where we found it, see is_external()
            if not image.is_active and image.external_url is not None:
                url = image.external_url
            found.append(ExternalImage(image, url, repo.public_path(image.zck_location)))
    return found


def find_pending_artifacts(repo: Repository, session) -> list[ExternalImage]:
    """
    Find the active images of channels with an image URL prefix that were not found
    at their URL yet, leaving out those that the next publication prunes.
    """
    check_external_images(repo, session)
    active = session.scalars(select(Image).where(Image.removed_at.is_(None))).all()
    kept = kept_images(active, repo.config.keep_versions)
    return [upload for upload in _external_images(repo, session, pending=True) if upload.image.verity_hash in kept]


def find_external_files(repo: Repository, session) -> list[ExternalImage]:
    """
    Find the images that have to stay below the image URL prefix of their channel:
    those the index lists, and those that left it but stay downloadable for their
    grace period. Any other file at that location is not needed by the repository.
    """
    return _external_images(repo, session, pending=False)
