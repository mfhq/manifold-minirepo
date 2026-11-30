# Copyright (C) 2026 Matthias Klumpp <matthias@tenstral.net>
#
# SPDX-License-Identifier: MPL-2.0

"""
Publishing the repository.

A publication writes the indices of what the database lists, and nothing else.
We build the new public tree next to the published one, from links to all files
of the published one but its indices, and then swap the two directories with
one rename.
"""

import os
import json
import shutil
from pathlib import Path
from datetime import datetime, timedelta
from collections import defaultdict
from dataclasses import field, dataclass

from sqlalchemy import select

from manifold_mrepo.db import PUBLISH_STATE_ID, Image, PublishState, utcnow
from manifold_mrepo.repo import Repository, RepositoryError
from manifold_mrepo.config import Config, ChannelConfig
from manifold_mrepo.layout import (
    CATALOG_NAME,
    ICON_INDEX_NAME,
    ROOT_INDEX_NAME,
    ROOT_SIGNATURE_NAME,
    COMPONENT_INDEX_NAME,
    arch_location,
    public_key_name,
)
from manifold_mrepo.catalog import build_catalog
from manifold_mrepo.bindings import GLib, Manifold
from manifold_mrepo.versions import newest_first
from manifold_mrepo.utils.files import write_file, link_or_copy, zstd_compress
from manifold_mrepo.utils.sshsig import SignatureError, public_key_of_signature
from manifold_mrepo.utils.hashing import hash_bytes
from manifold_mrepo.utils.renameat2 import exchange_paths

STAGING_SUFFIX = '.new'


def rfc3339(time: datetime) -> str:
    return time.strftime('%Y-%m-%dT%H:%M:%SZ')


def _json_bytes(data: dict) -> bytes:
    return (json.dumps(data, indent=2, ensure_ascii=False) + '\n').encode()


@dataclass
class PublishResult:
    """What a publication did."""

    published: bool = False
    architectures: list[str] = field(default_factory=list)


def is_index_file(config: Config, location: str) -> bool:
    """Whether a file of the public tree is one that every publication writes anew."""
    parts = location.split('/')
    if len(parts) == 1:
        return location in (ROOT_INDEX_NAME, ROOT_SIGNATURE_NAME, public_key_name(config.id))
    # "<channel>/<architecture>/<name>", the pool and the media directories are deeper than that
    return len(parts) == 3 and parts[2] in (COMPONENT_INDEX_NAME, CATALOG_NAME, ICON_INDEX_NAME)


def _publish_needed(repo: Repository, session, now: datetime) -> bool:
    for name in (ROOT_INDEX_NAME, public_key_name(repo.config.id)):
        if not repo.public_path(name).exists():
            return True
    state = session.get(PublishState, PUBLISH_STATE_ID)
    if state is None or state.dirty:
        return True
    # renew the root index once half of its validity period has passed
    return now >= state.date + (state.valid_until - state.date) / 2


def _raise(error: OSError):
    raise error


class _TreeBuilder:
    """Builds the public tree of the repository in a staging directory."""

    def __init__(self, repo: Repository, session, staging_dir: Path, now: datetime):
        self.repo = repo
        self.config = repo.config
        self.session = session
        self.staging_dir = staging_dir
        self.now = now
        # the architectures that some channel has images for
        self.architectures = set()

    def link_tree(self) -> None:
        """Link all files of the published tree into the staging directory, but its indices."""
        public_dir = self.repo.config.public_dir
        # a directory that we can not read would be missing from the new tree
        for dirpath, _, filenames in os.walk(public_dir, onerror=_raise):
            for name in filenames:
                path = Path(dirpath, name)
                location = path.relative_to(public_dir).as_posix()
                if not is_index_file(self.config, location):
                    link_or_copy(path, self.staging_dir / location)

    def _write_files(self, directory: Path, files: dict[str, bytes]) -> dict:
        """Write files, and return their file entries by name."""
        entries = {}
        for name, data in files.items():
            write_file(directory / name, data)
            entries[name] = hash_bytes(data).to_entry()
        return entries

    def _version_entry(self, image: Image) -> dict:
        return {
            'bundle': image.bundle_id,
            'version': image.version,
            'revision': image.revision,
            'manifest': {
                'location': image.manifest_location,
                'size': image.manifest_size,
                'sha256': image.manifest_sha256,
                'blake3': image.manifest_blake3,
            },
            'zck-header': {'size': image.zck_header_size, 'sha256': image.zck_header_sha256},
        }

    def _build_catalog(self, channel: ChannelConfig, arch: str, newest: list[Image]) -> dict[str, bytes]:
        """Build the catalog and the icon index of the newest images."""
        catalog = build_catalog(
            [image.component_xml for image in newest],
            self.config.origin(channel.name),
            arch,
            self.config.media_baseurl(channel.name, arch),
        )

        # the icon index lists icons by "<size>/<name>", as the catalog names them and clients store them
        icons = {}
        for image in newest:
            for catalog_file in image.catalog_files:
                if catalog_file.kind != 'icon':
                    continue
                icons[catalog_file.path] = {
                    'location': catalog_file.location,
                    'size': catalog_file.size,
                    'sha256': catalog_file.sha256,
                    'blake3': catalog_file.blake3,
                }

        return {
            CATALOG_NAME: zstd_compress(catalog),
            ICON_INDEX_NAME: zstd_compress(_json_bytes(dict(sorted(icons.items())))),
        }

    def _build_architecture(self, channel: ChannelConfig, arch: str, images: list[Image]) -> dict:
        """Write the files of a channel for one architecture, and return their file entries."""
        groups = defaultdict(list)
        for image in images:
            groups[image.component_id].append(image)
        ordered = {cid: newest_first(groups[cid]) for cid in sorted(groups)}

        components = {
            cid: {'versions': [self._version_entry(image) for image in versions]} for cid, versions in ordered.items()
        }
        files = {COMPONENT_INDEX_NAME: zstd_compress(_json_bytes({'components': components}))}
        files.update(self._build_catalog(channel, arch, [versions[0] for versions in ordered.values()]))
        self.architectures.add(arch)
        return self._write_files(self.staging_dir / arch_location(channel.name, arch), files)

    def build_root_index(self, serial: int, valid_until: datetime) -> bytes:
        """Build the whole tree, and return its root index."""
        active = self.session.scalars(select(Image).where(Image.removed_at.is_(None))).all()

        channels = {}
        for channel in self.config.channels.values():
            by_arch = defaultdict(list)
            for image in active:
                if image.channel == channel.name:
                    by_arch[image.architecture].append(image)

            channel_entry = {}
            if channel.image_url_prefix is not None:
                channel_entry['image-url-prefix'] = channel.image_url_prefix
            channel_entry['architectures'] = {
                arch: self._build_architecture(channel, arch, by_arch[arch]) for arch in sorted(by_arch)
            }
            channels[channel.name] = channel_entry

        root = {'id': self.config.id, 'summary': self.config.summary}
        if self.config.publisher_name is not None:
            publisher = {'name': self.config.publisher_name}
            if self.config.publisher_email is not None:
                publisher['email'] = self.config.publisher_email
            root['publisher'] = publisher
        root['serial'] = serial
        root['date'] = rfc3339(self.now)
        root['valid-until'] = rfc3339(valid_until)
        root['channels'] = channels
        return _json_bytes(root)


def _swap_into_place(staging_dir: Path, public_dir: Path) -> None:
    try:
        exchange_paths(staging_dir, public_dir)
    except OSError as e:
        raise RepositoryError(
            'Unable to replace {}: {}. Its filesystem has to support swapping directories with '
            'renameat2(), which NFS and CIFS do not.'.format(public_dir, e.strerror)
        )
    # the staging directory holds the old tree now; the new tree is published already, so
    # we do not fail over what is left of the old one, the next publication removes it
    shutil.rmtree(staging_dir, ignore_errors=True)


def publish(repo: Repository, *, force: bool = False) -> PublishResult:
    """
    Publish the repository, if anything changed, or if the root index has to be
    renewed.
    """
    config = repo.config
    public_dir = config.public_dir
    staging_dir = public_dir.parent / (public_dir.name + STAGING_SUFFIX)
    result = PublishResult()
    now = utcnow()

    repo.check_public_dir()
    # the first publication swaps the tree with an empty one
    public_dir.mkdir(parents=True, exist_ok=True)

    with repo.db.session() as session:
        if not force and not _publish_needed(repo, session, now):
            return result

        signer = repo.signer()
        state = session.get(PublishState, PUBLISH_STATE_ID)
        if state is not None:
            # the grace period of an image starts when it leaves the published index: the images that
            # were removed since the last publication were still in it, and leave it with this one
            for image in session.scalars(select(Image).where(Image.removed_at > state.date)):
                image.removed_at = now
        serial = max((state.serial if state is not None else 0) + 1, int(now.timestamp()))
        valid_until = now + timedelta(days=config.valid_days)
        shutil.rmtree(staging_dir, ignore_errors=True)
        staging_dir.mkdir(parents=True)
        builder = _TreeBuilder(repo, session, staging_dir, now)

        try:
            builder.link_tree()
            root_index = zstd_compress(builder.build_root_index(serial, valid_until))
            try:
                signature = signer.sign(Manifold.SignatureScope.REPO, GLib.Bytes.new(root_index))
            except GLib.Error as e:
                raise RepositoryError('Unable to sign the root index: {}'.format(e.message))
            # the signer does not know the public key of a key from $MREPO_SIGNING_KEY, or of a key file
            # without a .pub file next to it, so we read it from the signature
            try:
                public_key = public_key_of_signature(signature.get_data())
            except SignatureError as e:
                raise RepositoryError('Unable to read the key from the signature of the root index: {}'.format(e))
            write_file(staging_dir / ROOT_INDEX_NAME, root_index)
            write_file(staging_dir / ROOT_SIGNATURE_NAME, signature.get_data())
            write_file(staging_dir / public_key_name(config.id), (public_key + '\n').encode('ascii'))
            _swap_into_place(staging_dir, public_dir)
        except BaseException:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise

        if state is None:
            state = PublishState(id=PUBLISH_STATE_ID)
            session.add(state)
        state.serial = serial
        state.date = now
        state.valid_until = valid_until
        state.dirty = False

        result.published = True
        result.architectures = sorted(builder.architectures)

    return result
