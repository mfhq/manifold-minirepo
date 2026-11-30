# Copyright (C) 2026 Matthias Klumpp <matthias@tenstral.net>
#
# SPDX-License-Identifier: MPL-2.0

import os
import fcntl
import shutil
import logging
from pathlib import Path
from contextlib import contextmanager

from manifold_mrepo.db import Database
from manifold_mrepo.config import SIGNING_KEY_ENV, Config
from manifold_mrepo.bindings import GLib, Manifold

log = logging.getLogger(__name__)


class RepositoryError(Exception):
    """Something about the repository itself is wrong, so we can not continue."""


class Repository:
    """
    A repository: its configuration, its database and its files.

    The files are kept in the public tree itself: images and manifests in its
    pool, icons and screenshots in the media directories of the catalogs. A
    publication builds a new tree from links to the files of the current one,
    and cleanup removes what is no longer needed. Only temporary files are kept
    elsewhere, next to the tree.
    """

    def __init__(self, config: Config):
        self.config = config
        config.incoming_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)

        # zchunk keeps the chunks of an image in a temporary file in $TMPDIR until the zchunk file
        # is complete, so we point $TMPDIR to our temporary directory, which has room for images
        os.environ['TMPDIR'] = str(self.tmp_dir)

        self.db = Database(config.database)

    @property
    def tmp_dir(self) -> Path:
        """Where we prepare files, on the same filesystem as the public tree so they can be renamed into it."""
        public_dir = self.config.public_dir
        return public_dir.with_name(public_dir.name + '.tmp')

    def public_path(self, location: str) -> Path:
        """The path of a file of the public tree."""
        return self.config.public_dir / location

    def check_public_dir(self) -> None:
        """
        Check that the public tree is a plain directory, and not a mount point or a symbolic link,
        so we can rename files into it and replace it as a whole.
        """
        public_dir = self.config.public_dir
        if public_dir.is_symlink():
            raise RepositoryError(
                '{} is a symbolic link, which we would replace instead of the tree it points to. '
                'Use the path of that tree.'.format(public_dir)
            )
        if os.path.ismount(public_dir):
            raise RepositoryError(
                '{} is a mount point, which we can not replace. Use a directory below it.'.format(public_dir)
            )

    @contextmanager
    def lock(self):
        """Hold the lock of the repository, so no other process changes it at the same time."""
        database = self.config.database
        fd = os.open(database.with_name(database.name + '.lock'), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)
        try:
            try:
                fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                log.info('Waiting for another process to finish its work on this repository.')
                fcntl.lockf(fd, fcntl.LOCK_EX)
            yield
        finally:
            # closing the file releases the lock
            os.close(fd)

    def clear_tmp(self) -> None:
        """Remove everything from the temporary directory, like what an interrupted run left behind."""
        shutil.rmtree(self.tmp_dir, ignore_errors=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)

    def trusted_keys(self) -> Manifold.TrustedKeys:
        """The keys that may sign the bundles we import."""
        keys = Manifold.TrustedKeys.new()
        try:
            keys.add_dir(str(self.config.trusted_keys_dir))
        except GLib.Error as e:
            raise RepositoryError('Unable to load the trusted keys: {}'.format(e.message))
        if keys.is_empty():
            raise RepositoryError(
                'No key is trusted to sign bundles: {} holds no *.pub files. Add the public keys of the '
                'uploaders there, or set verify-signatures = false in [trust].'.format(self.config.trusted_keys_dir)
            )
        return keys

    def signer(self) -> Manifold.Signer:
        """The signer of the root index: the private key in $MREPO_SIGNING_KEY if it is set, or else signing-key."""
        key_data = os.environ.get(SIGNING_KEY_ENV)
        if not key_data and self.config.signing_key is None:
            raise RepositoryError(
                'There is no key to sign the repository with. Set signing-key in [repository], '
                'or put the private key into ${}.'.format(SIGNING_KEY_ENV)
            )
        try:
            if key_data:
                signer = Manifold.Signer.new_for_key_data(key_data)
            else:
                signer = Manifold.Signer.new_for_key(self.config.signing_key)
            signer.check_key()
        except GLib.Error as e:
            raise RepositoryError('Unable to sign the repository: {}'.format(e.message))
        return signer

    def close(self) -> None:
        self.db.dispose()
