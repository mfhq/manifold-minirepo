# Copyright (C) 2026 Matthias Klumpp <matthias@tenstral.net>
#
# SPDX-License-Identifier: MPL-2.0

import os
import re
import json
import shutil
import hashlib
import logging
import subprocess
from datetime import timedelta

import pytest
from conftest import ARCH, JXL_DATA, TestImage

from manifold_mrepo.db import PUBLISH_STATE_ID, Image, PublishState
from manifold_mrepo.repo import RepositoryError
from manifold_mrepo.manage import check_files, remove_images
from manifold_mrepo.cleanup import cleanup
from manifold_mrepo.publish import publish
from manifold_mrepo.bindings import GLib, Manifold, AppStream
from manifold_mrepo.importer import import_bundles
from manifold_mrepo.utils.files import zstd_decompress


def _versions(index: dict, component_id: str) -> list[str]:
    return ['{}-{}'.format(v['version'], v['revision']) for v in index['components'][component_id]['versions']]


def _check_root_signature(env, key) -> None:
    """Check that the root index is signed by key, and that the published public key is that key."""
    public_key = ' '.join(key.with_suffix('.pub').read_text().split()[:2])
    assert (env.public_dir / 'test_key.pub').read_text() == public_key + '\n'

    allowed = env.dir / 'allowed'
    allowed.write_text('repo ' + public_key + '\n')
    with open(env.public_dir / 'repo-index.json.zst', 'rb') as f:
        subprocess.run(
            ['ssh-keygen', '-Y', 'verify', '-f', str(allowed), '-I', 'repo', '-n', 'manifold.repo', '-s']
            + [str(env.public_dir / 'repo-index.sig')],
            stdin=f,
            check=True,
            capture_output=True,
        )


def _check_file(path, entry: dict) -> None:
    data = path.read_bytes()
    assert len(data) == entry['size']
    assert hashlib.sha256(data).hexdigest() == entry['sha256']


def test_import_and_publish(env):
    core = TestImage('org.example.Core', kind='core')
    app = TestImage('org.example.App', kind='app', base=core)
    env.bundle('app.manifold', [core, app])
    repo = env.repo()

    result = import_bundles(repo)
    assert result.rejected == {}
    assert sorted(result.added) == ['org.example.App 1-1 (x86_64)', 'org.example.Core 1-1 (x86_64)']
    # the bundle left the incoming directory
    assert not (env.incoming_dir / 'app.manifold').exists()

    assert publish(repo).published
    assert not (env.dir / 'public.new').exists()
    root = env.read_root_index()
    assert root['id'] == 'test'
    assert root['summary'] == 'Images for the tests'
    assert 'publisher' not in root
    # the origin of the channel is always test-main, so the root index doesn't repeat it
    channel = root['channels']['main']
    assert list(channel) == ['architectures']
    assert list(channel['architectures']) == [ARCH]

    # only the root index is signed, by the repository key, and it pins the files of the channel
    _check_root_signature(env, env.repo_key)
    arch_dir = env.public_dir / 'main' / ARCH
    assert sorted(channel['architectures'][ARCH]) == ['components.xml.zst', 'icons.json.zst', 'index.json.zst']
    for name, file_entry in channel['architectures'][ARCH].items():
        _check_file(arch_dir / name, file_entry)
    index = env.read_index()
    assert sorted(index['components']) == ['org.example.App', 'org.example.Core']

    # the manifest in the pool is the one from the bundle, and the zchunk file next to it holds the image it describes
    entry = index['components']['org.example.App']['versions'][0]
    assert entry['bundle'] == 'x86_64/org.example.App/1'
    assert entry['manifest']['location'].startswith('pool/org/example/App/')
    manifest_path = env.public_dir / entry['manifest']['location']
    _check_file(manifest_path, entry['manifest'])
    manifest_data = zstd_decompress(manifest_path.read_bytes())
    assert manifest_data == app.manifest(app.data())
    manifest = Manifold.Manifest.new_from_bytes(GLib.Bytes.new(manifest_data))
    zck_path = manifest_path.with_name(manifest_path.name.replace('.json.zst', '.raw.zck'))
    fd = os.open(zck_path, os.O_RDONLY)
    try:
        Manifold.zchunk_check_image(fd, manifest)
        _, header_size, header_sha256 = Manifold.zchunk_read_header(fd)
    finally:
        os.close(fd)
    assert entry['zck-header'] == {'size': header_size, 'sha256': header_sha256}

    # screenshot paths in the catalog stay relative to the media directory, which holds the screenshot
    catalog = zstd_decompress((arch_dir / 'components.xml.zst').read_bytes()).decode()
    assert '<image type="source">org.example.App/screenshot.jxl</image>' in catalog
    assert (arch_dir / 'media' / 'org.example.App' / 'screenshot.jxl').exists()
    # AppStream reads the joined components of the images as one catalog, with the origin and media URL of the channel
    mdata = AppStream.Metadata()
    mdata.set_format_style(AppStream.FormatStyle.CATALOG)
    mdata.parse_data(catalog, -1, AppStream.FormatKind.XML)
    assert mdata.get_origin() == 'test-main'
    components = {component.get_id(): component for component in mdata.get_components().as_array()}
    assert sorted(components) == ['org.example.App', 'org.example.Core']
    screenshot = components['org.example.App'].get_screenshots_all()[0].get_images_all()[0]
    assert screenshot.get_url() == 'https://example.org/repo/main/x86_64/media/org.example.App/screenshot.jxl'

    icons = json.loads(zstd_decompress((arch_dir / 'icons.json.zst').read_bytes()))
    assert list(icons) == ['64x64/org.example.App.jxl']
    _check_file(env.public_dir / icons['64x64/org.example.App.jxl']['location'], icons['64x64/org.example.App.jxl'])
    assert check_files(repo) == []


def test_rejected_bundles(env):
    core = TestImage('org.example.Core')
    env.bundle('unsigned.manifold', [core], signed=False)
    env.bundle('other.manifold', [TestImage('org.example.Other')], key=env.other_key)
    repo = env.repo()

    result = import_bundles(repo)
    assert sorted(result.rejected) == ['other.manifold', 'unsigned.manifold']
    assert result.added == []
    rejected_dir = env.incoming_dir / 'rejected'
    assert (rejected_dir / 'unsigned.manifold').exists()
    assert 'not signed' in (rejected_dir / 'unsigned.manifold.reason').read_text()
    assert 'not made by a trusted key' in (rejected_dir / 'other.manifold.reason').read_text()

    # without signature checks, any bundle is fine
    env.write_config('[trust]\nverify-signatures = false\n')
    os.replace(rejected_dir / 'unsigned.manifold', env.incoming_dir / 'unsigned.manifold')
    assert import_bundles(env.repo()).added == ['org.example.Core 1-1 (x86_64)']


def test_bases(env):
    platform = TestImage('org.example.Platform', kind='platform')
    kit = TestImage('org.example.Kit', kind='kit', base=platform)
    lost_kit = TestImage('org.example.LostKit', kind='kit', base=platform)
    # bundles are imported in the order of their names, so the app comes before its kit
    env.bundle('a-app.manifold', [TestImage('org.example.App', kind='app', base=kit)])
    env.bundle('b-kit.manifold', [kit])
    env.bundle('c-other.manifold', [TestImage('org.example.Other', kind='app', base=lost_kit)])
    repo = env.repo()

    # the app waits for its kit, while the platform below the kit may come from another repository
    result = import_bundles(repo)
    assert result.imported == ['b-kit.manifold', 'a-app.manifold']
    assert list(result.rejected) == ['c-other.manifold']
    reason = (env.incoming_dir / 'rejected' / 'c-other.manifold.reason').read_text()
    assert 'builds on the kit org.example.LostKit 1, which is neither in the bundle nor in the repository' in reason


def _icon_location(env, name: str) -> str:
    icons = json.loads(zstd_decompress((env.public_dir / 'main' / ARCH / 'icons.json.zst').read_bytes()))
    entry = icons[name]
    _check_file(env.public_dir / entry['location'], entry)
    return entry['location']


def test_catalog_files(env):
    core = TestImage('org.example.Core')
    env.bundle('app1.manifold', [core, TestImage('org.example.App', kind='app', version='1', base=core, seed='one')])
    env.bundle('app2.manifold', [TestImage('org.example.App', kind='app', version='2', base=core, seed='two')])
    repo = env.repo()
    import_bundles(repo)
    publish(repo)

    # icons keep the names the catalog gives them, in a directory named after a checksum of the icons
    location2 = _icon_location(env, '64x64/org.example.App.jxl')
    assert re.fullmatch(r'main/x86_64/media/org/example/App/[0-9a-f]{32}/icons/64x64/org\.example\.App\.jxl', location2)

    # both versions share their screenshot
    screenshot = env.public_dir / 'main' / ARCH / 'media' / 'org.example.App' / 'screenshot.jxl'
    assert screenshot.read_bytes() == JXL_DATA
    assert check_files(repo) == []

    # a published file never changes, so a different screenshot at the same path is refused
    other = JXL_DATA + b'other'
    env.bundle('app3.manifold', [TestImage('org.example.App', kind='app', version='3', base=core, screenshot=other)])
    assert 'has a different file at' in import_bundles(repo).rejected['app3.manifold']
    assert screenshot.read_bytes() == JXL_DATA

    # the files of an older version stay as well, so it can become the newest version again
    remove_images(repo, 'org.example.App', '2')
    publish(repo)
    location1 = _icon_location(env, '64x64/org.example.App.jxl')
    assert location1 != location2
    # and cleanup keeps them, as well as the shared screenshot
    cleanup(repo)
    assert check_files(repo) == []


def test_files_of_rejected_bundles(env):
    core = TestImage('org.example.Core')
    env.bundle('core.manifold', [core])
    repo = env.repo()
    import_bundles(repo)
    publish(repo)

    # the files of the app stay in the public tree when the other image of its bundle is refused
    bad = TestImage('org.example.App', kind='app', base=core, seed='bad', screenshot=JXL_DATA + b'bad')
    env.bundle('bad.manifold', [bad, TestImage('org.example.Core', seed='other')])
    assert 'bad.manifold' in import_bundles(repo).rejected

    # but no image has them, so a later bundle replaces them
    env.bundle('good.manifold', [TestImage('org.example.App', kind='app', base=core, screenshot=JXL_DATA + b'good')])
    assert import_bundles(repo).rejected == {}
    publish(repo)
    screenshot = env.public_dir / 'main' / ARCH / 'media' / 'org.example.App' / 'screenshot.jxl'
    assert screenshot.read_bytes() == JXL_DATA + b'good'
    assert check_files(repo) == []


def test_cleanup_removes_unused_files(env):
    from click.testing import CliRunner

    from manifold_mrepo.cli import cli

    def files() -> set[str]:
        return {p.relative_to(env.public_dir).as_posix() for p in env.public_dir.rglob('*') if p.is_file()}

    core = TestImage('org.example.Core')
    env.bundle('core.manifold', [core])
    repo = env.repo()
    import_bundles(repo)
    publish(repo)
    published = files()

    # a rejected bundle leaves files behind, which publications keep, like any other file in the tree
    bad = TestImage('org.example.App', kind='app', base=core, seed='bad')
    env.bundle('bad.manifold', [bad, TestImage('org.example.Core', seed='other')])
    assert 'bad.manifold' in import_bundles(repo).rejected
    (env.public_dir / 'README').write_text('Hello\n')
    assert publish(repo, force=True).published
    # the zchunk file and manifest of the app, its icon, its screenshot, and our README
    assert len(files() - published) == 5

    # cleanup removes what no image needs from the pool and the media directories, and nothing else
    config = str(env.dir / 'manifold-repo.toml')
    result = CliRunner().invoke(cli, ['-c', config, 'cleanup'])
    assert result.exit_code == 0, result.output
    assert 'Removed 4 unused files' in result.output
    assert files() == published | {'README'}
    assert not (env.public_dir / 'pool' / 'org' / 'example' / 'App').exists()
    assert not (env.public_dir / 'main' / ARCH / 'media' / 'org.example.App').exists()
    assert check_files(repo) == []


class _SameDataImage(TestImage):
    """An image whose data does not change with its revision."""

    def data(self) -> bytes:
        return TestImage(self.component_id, version=self.version).data()


def test_same_image_with_other_metadata(env):
    repo = env.repo()
    env.bundle('core1.manifold', [_SameDataImage('org.example.Core', revision=1)])
    import_bundles(repo)

    # the same bundle again is fine, there is nothing to add
    env.bundle('again.manifold', [_SameDataImage('org.example.Core', revision=1)])
    result = import_bundles(repo)
    assert result.rejected == {} and result.added == []

    # but the image can not come with a different manifest, as we keep the one we have
    env.bundle('core2.manifold', [_SameDataImage('org.example.Core', revision=2)])
    assert 'different manifest' in import_bundles(repo).rejected['core2.manifold']


def test_invalid_images(env):
    repo = env.repo()
    base = TestImage('org.example.Base')
    for name, images in (
        # clients refuse pool locations with empty parts
        ('dots.manifold', [TestImage('org.example..Core')]),
        ('end.manifold', [TestImage('org.example.Core.')]),
        # and an icon index with large icons
        ('icon.manifold', [base, TestImage('org.example.App', kind='app', base=base, icon=JXL_DATA + bytes(2 << 20))]),
    ):
        env.bundle(name, images)
    result = import_bundles(repo)
    assert 'empty part' in result.rejected['dots.manifold']
    assert 'empty part' in result.rejected['end.manifold']
    assert 'larger than 2 MiB' in result.rejected['icon.manifold']

    # clients can not order two versions that compare as the same
    env.bundle('core.manifold', [TestImage('org.example.Core', version='1.0')])
    env.bundle('core2.manifold', [TestImage('org.example.Core', version='1.00')])
    result = import_bundles(repo)
    assert 'core.manifold' not in result.rejected
    assert 'same version as 1.00' in result.rejected['core2.manifold']


def test_base_of_other_architecture(env):
    repo = env.repo()
    core = TestImage('org.example.Core')
    kit = TestImage('org.example.Kit', kind='kit', base=core)
    app = TestImage('org.example.App', kind='app', base=kit, arch='aarch64')
    env.bundle('app.manifold', [core, kit, app])
    assert 'neither in the bundle nor in the repository' in import_bundles(repo).rejected['app.manifold']


def test_sdk_bases(env):
    repo = env.repo()
    platform = TestImage('org.example.Platform', kind='platform')
    kit = TestImage('org.example.Kit', kind='kit', base=platform)
    app = TestImage('org.example.App', kind='app', base=kit)
    env.bundle('app.manifold', [kit, app])
    import_bundles(repo)

    # an SDK needs the SDK of the layer below it, too; platforms may come from another repository
    platform_sdk = TestImage('org.example.Platform.Sdk', kind='platform', base=platform, sdk=True)
    kit_sdk = TestImage('org.example.Kit.Sdk', kind='kit', base=kit, base_sdk=platform_sdk, sdk=True)
    app_sdk = TestImage('org.example.App.Sdk', kind='app', base=app, base_sdk=kit_sdk, sdk=True)
    env.bundle('app-sdk.manifold', [app_sdk])
    assert 'neither in the bundle nor' in import_bundles(repo).rejected['app-sdk.manifold']
    env.bundle('sdks.manifold', [kit_sdk, app_sdk])
    assert import_bundles(repo).rejected == {}

    # an SDK builds on exactly one revision of its base, so a new revision of the kit is added,
    # but the old one stays in the index as long as the SDK of the kit needs it
    kit2 = TestImage('org.example.Kit', kind='kit', base=platform, revision=2)
    env.bundle('kit2.manifold', [kit2])
    assert import_bundles(repo).rejected == {}
    publish(repo)
    assert _versions(env.read_index(), 'org.example.Kit') == ['1-2', '1-1']

    # an SDK of a revision we do not have is refused
    kit3 = TestImage('org.example.Kit', kind='kit', base=platform, revision=3)
    env.bundle(
        'kit-sdk3.manifold', [TestImage('org.example.Kit.Sdk', kind='kit', base=kit3, base_sdk=platform_sdk, sdk=True)]
    )
    assert 'org.example.Kit 1-3, which is neither' in import_bundles(repo).rejected['kit-sdk3.manifold']

    # and the SDK of the kit can not be removed, as the SDK of the app builds on it
    with pytest.raises(RepositoryError, match='org.example.App.Sdk 1-1'):
        remove_images(repo, 'org.example.Kit.Sdk')

    # once the SDKs are rebuilt, in bundles of their own, cleanup prunes the old revisions
    kit_sdk2 = TestImage('org.example.Kit.Sdk', kind='kit', revision=2, base=kit2, base_sdk=platform_sdk, sdk=True)
    env.bundle('kit-sdk2.manifold', [kit_sdk2])
    env.bundle(
        'app-sdk2.manifold',
        [TestImage('org.example.App.Sdk', kind='app', revision=2, base=app, base_sdk=kit_sdk2, sdk=True)],
    )
    assert import_bundles(repo).rejected == {}
    cleanup(repo)
    publish(repo)
    index = env.read_index()
    for component_id in ('org.example.Kit', 'org.example.Kit.Sdk', 'org.example.App.Sdk'):
        assert _versions(index, component_id) == ['1-2']


def test_remove_base(env):
    repo = env.repo()
    core = TestImage('org.example.Core')
    kit = TestImage('org.example.Kit', kind='kit', base=core)
    env.bundle('app.manifold', [core, kit, TestImage('org.example.App', kind='app', base=kit)])
    import_bundles(repo)

    # the kit can not go while the app builds on it, the core can, as it may come from elsewhere
    with pytest.raises(RepositoryError, match='org.example.App 1-1'):
        remove_images(repo, 'org.example.Kit')
    assert len(remove_images(repo, 'org.example.Core')) == 1
    assert len(remove_images(repo, 'org.example.App')) == 1
    assert len(remove_images(repo, 'org.example.Kit')) == 1


def test_local_errors_keep_bundles(env, monkeypatch):
    repo = env.repo()
    path = env.bundle('core.manifold', [TestImage('org.example.Core')])

    def fail(*args):
        raise GLib.Error.new_literal(Manifold.error_quark(), 'No space left on device', int(Manifold.Error.FAILED))

    # an error of ours does not reject the bundle, it stays in the queue
    monkeypatch.setattr(Manifold, 'zchunk_write_image', fail)
    with pytest.raises(GLib.Error, match='No space left'):
        import_bundles(repo)
    assert path.exists()

    # update publishes anyway, so the root index is renewed
    from click.testing import CliRunner

    from manifold_mrepo.cli import cli

    result = CliRunner().invoke(cli, ['-c', str(env.dir / 'manifold-repo.toml'), 'update'])
    assert result.exit_code != 0 and 'No space left' in result.output
    assert env.read_root_index()['channels']['main']['architectures'] == {}

    monkeypatch.undo()
    assert import_bundles(repo).added == ['org.example.Core 1-1 (x86_64)']


def test_revisions(env):
    repo = env.repo()
    env.bundle('core1.manifold', [TestImage('org.example.Core', revision=1)])
    import_bundles(repo)
    publish(repo)
    old_files = sorted(p.name for p in (env.public_dir / 'pool' / 'org/example/Core').iterdir())

    # a new revision of the version is added next to the old one, until cleanup prunes that
    env.bundle('core2.manifold', [TestImage('org.example.Core', revision=2)])
    assert import_bundles(repo).added == ['org.example.Core 1-2 (x86_64)']
    publish(repo)
    assert _versions(env.read_index(), 'org.example.Core') == ['1-2', '1-1']
    assert cleanup(repo).retired == ['org.example.Core 1-1 (x86_64)']
    publish(repo)
    assert _versions(env.read_index(), 'org.example.Core') == ['1-2']
    # its files stay downloadable for clients that still have the older index
    files = {p.name for p in (env.public_dir / 'pool' / 'org/example/Core').iterdir()}
    assert set(old_files) < files

    # the same revision as a different image is refused, as clients could not order the two
    env.bundle('core2b.manifold', [TestImage('org.example.Core', revision=2, seed='b')])
    assert 'as a different image' in import_bundles(repo).rejected['core2b.manifold']

    # an older revision is only added, and cleanup prunes it again
    env.bundle('core1b.manifold', [TestImage('org.example.Core', revision=1, seed='b')])
    assert import_bundles(repo).added == ['org.example.Core 1-1 (x86_64)']
    assert cleanup(repo).retired == ['org.example.Core 1-1 (x86_64)']
    publish(repo)
    assert _versions(env.read_index(), 'org.example.Core') == ['1-2']


def test_retention_keeps_bases(env):
    env.write_config(repository='keep-versions = 1\n')
    repo = env.repo()
    core1 = TestImage('org.example.Core', version='1')
    core2 = TestImage('org.example.Core', version='2')
    env.bundle('app1.manifold', [core1, TestImage('org.example.App', kind='app', version='1', base=core1)])
    env.bundle('core2.manifold', [core2])
    import_bundles(repo)

    # the app still builds on the first core, so both cores stay, the newest first
    assert cleanup(repo).retired == []
    publish(repo)
    index = env.read_index()
    assert _versions(index, 'org.example.Core') == ['2-1', '1-1']
    assert _versions(index, 'org.example.App') == ['1-1']

    # once the app moves on, the old core and the old app leave the index
    env.bundle('app2.manifold', [TestImage('org.example.App', kind='app', version='2', base=core2)])
    import_bundles(repo)
    assert sorted(cleanup(repo).retired) == ['org.example.App 1-1 (x86_64)', 'org.example.Core 1-1 (x86_64)']
    publish(repo)
    index = env.read_index()
    assert _versions(index, 'org.example.Core') == ['2-1']
    assert _versions(index, 'org.example.App') == ['2-1']


def test_republish_and_expiry(env):
    repo = env.repo()
    env.bundle('core.manifold', [TestImage('org.example.Core')])
    import_bundles(repo)
    publish(repo)
    serial = env.read_root_index()['serial']
    catalog_path = env.public_dir / 'main' / ARCH / 'components.xml.zst'
    catalog = catalog_path.read_bytes()

    # nothing changed, so nothing is published, unless we are asked to
    assert not publish(repo).published
    env.write_config(repository='publisher-name = "Example Software"\npublisher-email = "repo@example.org"\n')
    repo = env.repo()
    assert publish(repo, force=True).published
    root = env.read_root_index()
    assert root['serial'] > serial
    assert root['publisher'] == {'name': 'Example Software', 'email': 'repo@example.org'}
    assert catalog_path.read_bytes() == catalog

    # the root index is published again once half of its validity has passed
    with repo.db.session() as session:
        state = session.get(PublishState, PUBLISH_STATE_ID)
        state.date -= timedelta(days=4)
        state.valid_until -= timedelta(days=4)
    assert publish(repo).published

    # a removed image leaves the index with the next publication, but its files stay for the grace period
    assert len(remove_images(repo, 'org.example.Core')) == 1
    assert publish(repo).published
    # a channel without images has no architectures
    assert env.read_root_index()['channels']['main']['architectures'] == {}
    assert cleanup(repo).deleted == []
    assert (env.public_dir / 'pool' / 'org').exists()

    # cleanup deletes it, and its files, once the grace period is over
    with repo.db.session() as session:
        for image in session.query(Image):
            image.removed_at -= timedelta(days=repo.config.grace_days + 1)
    result = cleanup(repo)
    assert result.deleted == ['org.example.Core 1-1 (x86_64)']
    assert result.removed_files == 2
    assert not (env.public_dir / 'pool').exists()
    assert not publish(repo).published


def test_external_images(env, https_dir, caplog):
    served_dir, base_url = https_dir.path, https_dir.url
    # the prefix may end with a "/", which is not published
    env.write_config('[channels.main]\nimage-url-prefix = "{}/images/"\nomit-local-images = true\n'.format(base_url))
    repo = env.repo()
    env.bundle('core.manifold', [TestImage('org.example.Core')])
    import_bundles(repo)

    from manifold_mrepo.external import find_pending_artifacts

    # an image that is not at its URL yet is published from the repository
    with repo.db.session() as session:
        pending = find_pending_artifacts(repo, session)
        assert len(pending) == 1
        upload = pending[0]
        file_name = upload.image.zck_name
        assert upload.url == '{}/images/{}'.format(base_url, file_name)
    publish(repo)
    assert len(list(env.public_dir.rglob('*.raw.zck'))) == 1

    # a different file at the URL does not count
    (served_dir / 'images').mkdir()
    (served_dir / 'images' / file_name).write_bytes(b'not the image')
    cleanup(repo)
    assert len(list(env.public_dir.rglob('*.raw.zck'))) == 1

    # hosts like GitHub redirect to another location, which has to be https as well
    from manifold_mrepo.external import find_external_image

    shutil.copy(upload.path, served_dir / 'images' / file_name)
    with repo.db.session() as session:
        image = session.query(Image).one()
        https_dir.redirects['/moved/' + file_name] = '{}/images/{}'.format(base_url, file_name)
        assert find_external_image(repo, '{}/moved/{}'.format(base_url, file_name), image)
        https_dir.redirects['/moved/' + file_name] = '{}/images/{}'.format(base_url.replace('https', 'http'), file_name)
        caplog.set_level(logging.DEBUG, logger='manifold_mrepo.external')
        assert not find_external_image(repo, '{}/moved/{}'.format(base_url, file_name), image)
        assert 'not an https URL' in caplog.text

    # once the image is found at its URL, cleanup removes its zchunk file from the public tree
    assert cleanup(repo).removed_files == 1
    assert list(env.public_dir.rglob('*.raw.zck')) == []
    assert env.read_root_index()['channels']['main']['image-url-prefix'] == base_url + '/images'
    with repo.db.session() as session:
        assert find_pending_artifacts(repo, session) == []
    # and publications do not bring it back
    assert publish(repo, force=True).published
    assert list(env.public_dir.rglob('*.raw.zck')) == []


def test_external_config_changes(env, https_dir):
    from manifold_mrepo.config import ConfigError, load_config

    def write_config(omit: bool, prefix: str | None = https_dir.url) -> None:
        env.write_config(
            '[channels.main]\n'
            + ('image-url-prefix = "{}"\n'.format(prefix) if prefix is not None else '')
            + 'omit-local-images = {}\n'.format('true' if omit else 'false')
        )

    def local_images() -> int:
        return len(list(env.public_dir.rglob('*.raw.zck')))

    write_config(omit=False)
    repo = env.repo()
    env.bundle('core.manifold', [TestImage('org.example.Core')])
    import_bundles(repo)
    publish(repo)
    zck = next(env.public_dir.rglob('*.raw.zck'))
    uploaded = https_dir.path / zck.name
    shutil.copy(zck, uploaded)
    cleanup(repo)
    assert local_images() == 1

    # a zchunk file is only removed once we checked again that the image is at its URL
    uploaded.unlink()
    write_config(omit=True)
    repo = env.repo()
    cleanup(repo)
    assert local_images() == 1
    shutil.copy(zck, uploaded)
    cleanup(repo)
    assert local_images() == 0

    # without omit-local-images, the image is still served from its URL
    write_config(omit=False)
    repo = env.repo()
    assert publish(repo, force=True).published
    assert local_images() == 0
    assert check_files(repo) == []

    # without the prefix, it is nowhere
    write_config(omit=True, prefix=None)
    with pytest.raises(ConfigError, match='needs an image-url-prefix'):
        load_config(env.dir / 'manifold-repo.toml')
    write_config(omit=False, prefix=None)
    repo = env.repo()
    assert len(check_files(repo)) == 1


def test_omit_waits_for_published_prefix(env, https_dir):
    env.bundle('core1.manifold', [TestImage('org.example.Core', version='1')])
    env.bundle('core2.manifold', [TestImage('org.example.Core', version='2')])
    repo = env.repo()
    import_bundles(repo)
    publish(repo)
    with repo.db.session() as session:
        locations = {image.version: image.zck_location for image in session.query(Image)}
    zck1, zck2 = env.public_dir / locations['1'], env.public_dir / locations['2']
    for zck in (zck1, zck2):
        shutil.copy(zck, https_dir.path / zck.name)

    # clients with the published index do not know the prefix yet, so they still need the local files
    env.write_config('[channels.main]\nimage-url-prefix = "{}"\nomit-local-images = true\n'.format(https_dir.url))
    repo = env.repo()
    assert cleanup(repo).removed_files == 0
    assert zck1.exists() and zck2.exists()

    # once they do, only a removed image keeps its local file, for clients with an older index
    remove_images(repo, 'org.example.Core', '1')
    publish(repo, force=True)
    assert cleanup(repo).removed_files == 1
    assert zck1.exists() and not zck2.exists()


def test_pending_uploads_command(env, https_dir):
    from click.testing import CliRunner

    from manifold_mrepo.cli import cli

    config = env.write_config('[channels.main]\nimage-url-prefix = "{}"\n'.format(https_dir.url))
    env.bundle('core.manifold', [TestImage('org.example.Core')])
    import_bundles(env.repo())

    # the links of an earlier run whose upload did not finish can stay
    uploads = env.dir / 'uploads'
    for _ in range(2):
        result = CliRunner().invoke(cli, ['-c', str(config), 'external-pending', '--link-to', str(uploads)])
        assert result.exit_code == 0, result.output
        assert len(list(uploads.iterdir())) == 1

    # but a copy that was cut short is made again
    (upload,) = uploads.iterdir()
    size = upload.stat().st_size
    upload.unlink()
    upload.write_bytes(b'partial')
    result = CliRunner().invoke(cli, ['-c', str(config), 'external-pending', '--link-to', str(uploads)])
    assert result.exit_code == 0, result.output
    assert upload.stat().st_size == size


def test_pending_uploads_of_pruned_images(env, https_dir):
    from manifold_mrepo.external import find_pending_artifacts

    env.write_config(
        '[channels.main]\nimage-url-prefix = "{}"\n'.format(https_dir.url), repository='keep-versions = 1\n'
    )
    repo = env.repo()
    env.bundle('core1.manifold', [TestImage('org.example.Core', version='1')])
    env.bundle('core2.manifold', [TestImage('org.example.Core', version='2')])
    import_bundles(repo)

    # importing only adds, so both versions are in the index and need an upload, until cleanup prunes one
    with repo.db.session() as session:
        assert sorted(upload.image.version for upload in find_pending_artifacts(repo, session)) == ['1', '2']
    cleanup(repo)
    with repo.db.session() as session:
        assert [upload.image.version for upload in find_pending_artifacts(repo, session)] == ['2']


def test_grace_starts_at_publication(env):
    repo = env.repo()
    env.bundle('core1.manifold', [TestImage('org.example.Core', version='1')])
    env.bundle('core2.manifold', [TestImage('org.example.Core', version='2')])
    import_bundles(repo)
    publish(repo)

    # an image that was removed long before the next publication is still in the index until then
    assert len(remove_images(repo, 'org.example.Core', '1')) == 1
    with repo.db.session() as session:
        state = session.get(PublishState, PUBLISH_STATE_ID)
        state.date -= timedelta(days=repo.config.grace_days + 2)
        state.valid_until -= timedelta(days=repo.config.grace_days + 2)
        for image in session.query(Image).where(Image.removed_at.is_not(None)):
            image.removed_at -= timedelta(days=repo.config.grace_days + 1)
    assert cleanup(repo).deleted == []
    assert publish(repo).published
    assert cleanup(repo).deleted == []
    assert len(list((env.public_dir / 'pool').rglob('*.raw.zck'))) == 2


def test_public_dir_checks(env):
    from manifold_mrepo.config import ConfigError, load_config

    # we replace the public tree as a whole, so nothing else can be in it
    for paths in (
        'database = "public/mrepo.sqlite"\n',
        'incoming = "public/incoming"\n',
        'public = "."\n',
        'public = "../{}"\n'.format(env.dir.name),
    ):
        path = env.write_config('[paths]\n' + paths)
        with pytest.raises(ConfigError, match='can not be in the public tree'):
            load_config(path)

    # and not a symbolic link, which we would replace instead of the tree it points to
    target = env.dir / 'srv'
    target.mkdir()
    env.public_dir.symlink_to(target)
    env.write_config()
    repo = env.repo()
    with pytest.raises(RepositoryError, match='symbolic link'):
        publish(repo)


def test_unreadable_tree(env, monkeypatch):
    env.bundle('core.manifold', [TestImage('org.example.Core')])
    repo = env.repo()
    import_bundles(repo)
    publish(repo)
    root = env.read_root_index()

    # a directory that we can not read would be missing from the new tree, so nothing is published;
    # we fail to list it ourselves, as root (like in CI containers) can read it whatever its mode is
    pool_dir = env.public_dir / 'pool' / 'org'
    scandir = os.scandir

    def unreadable_scandir(path='.'):
        # os.walk() passes paths as strings, shutil.rmtree() also passes file descriptors
        if path == str(pool_dir):
            raise PermissionError(13, 'Permission denied', str(path))
        return scandir(path)

    monkeypatch.setattr(os, 'scandir', unreadable_scandir)
    with pytest.raises(PermissionError):
        publish(repo, force=True)
    monkeypatch.undo()
    assert env.read_root_index() == root
    assert check_files(repo) == []


def test_external_files(env, https_dir):
    base_url = https_dir.url
    env.write_config('[channels.main]\nimage-url-prefix = "{}"\n'.format(base_url))
    repo = env.repo()
    env.bundle('core.manifold', [TestImage('org.example.Core')])
    import_bundles(repo)
    publish(repo)

    from manifold_mrepo.external import find_external_files

    def external_files() -> list[str]:
        with repo.db.session() as session:
            return [external.image.zck_name for external in find_external_files(repo, session)]

    # an image is listed even before it was found at its URL
    first = external_files()
    assert len(first) == 1 and first[0].endswith('.raw.zck')

    # an image that left the index is still needed during its grace period, for clients with an older index
    env.bundle('core2.manifold', [TestImage('org.example.Core', version='2')])
    import_bundles(repo)
    assert len(remove_images(repo, 'org.example.Core', '1')) == 1
    publish(repo)
    assert len(external_files()) == 2 and first[0] in external_files()

    # once the grace period is over, only the images of the index are left
    with repo.db.session() as session:
        for image in session.query(Image).where(Image.removed_at.is_not(None)):
            image.removed_at -= timedelta(days=repo.config.grace_days + 1)
    cleanup(repo)
    remaining = external_files()
    assert len(remaining) == 1 and remaining[0] != first[0]


def test_signing_key_from_environment(env, monkeypatch):
    env.bundle('core.manifold', [TestImage('org.example.Core')])
    env.write_config(signing_key=None)
    repo = env.repo()
    assert repo.config.signing_key is None
    import_bundles(repo)

    monkeypatch.delenv('MREPO_SIGNING_KEY', raising=False)
    with pytest.raises(RepositoryError, match='no key to sign'):
        publish(repo)
    assert not (env.public_dir / 'repo-index.json.zst').exists()

    # the key in the environment is used instead of signing-key, even without the newline at its end
    env.write_config()
    repo = env.repo()
    monkeypatch.setenv('MREPO_SIGNING_KEY', env.other_key.read_text().strip())
    assert publish(repo).published
    _check_root_signature(env, env.other_key)

    # the public key is part of the tree, so it is written again when it is missing
    (env.public_dir / 'test_key.pub').unlink()
    assert publish(repo).published
    _check_root_signature(env, env.other_key)


def test_config_errors(env):
    from manifold_mrepo.config import ConfigError, load_config

    for extra in (
        '[channels.beta]\n',
        '[channels.main]\nimage-url-prefix = "ftp://example.org/images"\n',
        '[channels.main]\nimage-url-prefix = "http://example.org/images"\n',
        '[channels.main]\nimage-url-prefix = "https://example.org/images?tag=1"\n',
        '[channels.main]\nimage-url-prefix = "https://example.org/images#top"\n',
    ):
        path = env.write_config(extra)
        with pytest.raises(ConfigError):
            load_config(path)

    # a publisher email needs a name, has to look like an address, and both are one line
    for repository in (
        'publisher-email = "repo@example.org"\n',
        'publisher-name = "Example"\npublisher-email = "not an address"\n',
        'publisher-name = "Two\\nlines"\n',
    ):
        path = env.write_config(repository=repository)
        with pytest.raises(ConfigError):
            load_config(path)

    # the repository URL has to be https, as clients only download over https
    def plain_config(repo_id: str = 'test', summary: str = 'Test', url: str = 'https://example.org'):
        path = env.dir / 'plain.toml'
        path.write_text(
            '[repository]\nid = {}\nsummary = {}\nurl = "{}"\nsigning-key = "key"\n'.format(
                json.dumps(repo_id), json.dumps(summary), url
            )
        )
        return path

    load_config(plain_config())
    load_config(plain_config(summary='Images\u00a0for tests'))
    for path in (
        plain_config(url='ftp://example.org'),
        plain_config(url='http://example.org'),
        # clients refuse these IDs and texts as well
        plain_config(repo_id='test\n'),
        plain_config(repo_id='manifold-local-test'),
        plain_config(summary='Images\tfor tests'),
        plain_config(summary='\u202eImages'),
        plain_config(summary='x' * 513),
    ):
        with pytest.raises(ConfigError):
            load_config(path)

    # a section that is not a table is an error, too
    for text in ('repository = "x"\n', '[channels]\nmain = 1\n'):
        path = plain_config()
        path.write_text(text if text.startswith('repository') else path.read_text() + text)
        with pytest.raises(ConfigError, match='must be a table'):
            load_config(path)

    # a key path is relative to the configuration file
    config = load_config(env.write_config())
    assert config.url == 'https://example.org/repo'
    assert config.signing_key == str(env.dir / 'keys' / 'repo')
