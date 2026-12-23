# -----------------------------------------------------------------------------
# Getting Things GNOME! - a personal organizer for the GNOME desktop
# -----------------------------------------------------------------------------

"""Regression tests for saving the data file and finding its backups.

save() used to rename the good file to gtg_data.xml__ and then write
the main file in place. A failed write (disk full) left a partial main
file, and the next save renamed that partial file over the good copy.
On top of that, get_backup_path(path, 0) returned the bare backup path
instead of .bak.0, so the freshest backup was never tried on load.
"""

import os

import pytest

from GTG.core.datastore import Datastore


@pytest.fixture
def data_path(tmp_path, monkeypatch):
    # Never look for old-format files outside the test directory.
    monkeypatch.setattr(Datastore, 'find_old_path', lambda self, d: None)
    return str(tmp_path / 'gtg_data.xml')


def saved_store(path, *titles):
    ds = Datastore()
    for title in titles:
        ds.tasks.new(title)
    ds.save(path)
    return ds


def titles_in(path):
    ds = Datastore()
    ds.find_and_load_file(path)
    return sorted(t.title for t in ds.tasks.data), ds.backup_info


def bak(path, number):
    dirname, filename = os.path.split(path)
    return os.path.join(dirname, 'backup', f'{filename}.bak.{number}')


def read(path):
    with open(path, 'rb') as stream:
        return stream.read()


def test_backup_path_zero_is_bak0(data_path):
    assert Datastore.get_backup_path(data_path, 0).endswith(
        os.path.join('backup', 'gtg_data.xml.bak.0'))
    assert Datastore.get_backup_path(data_path).endswith(
        os.path.join('backup', 'gtg_data.xml'))


def test_load_falls_back_on_bak0_first(data_path):
    saved_store(data_path, 'old')
    saved_store(data_path, 'fresh')  # bak.0 = fresh, bak.1 = old
    open(data_path, 'w').close()     # main file truncated by a crash

    titles, info = titles_in(data_path)
    assert titles == ['fresh']
    assert info['name'].endswith('gtg_data.xml.bak.0')


def test_load_tries_last_rotated_backup(data_path):
    saved_store(data_path, 'only')
    last = bak(data_path, Datastore.BACKUPS_NUMBER)
    os.rename(bak(data_path, 0), last)
    open(data_path, 'w').close()

    titles, info = titles_in(data_path)
    assert titles == ['only']
    assert info['name'] == last


class DiskFullTree:
    """Writes a few bytes, then fails like a full disk."""

    def write(self, stream, **kwargs):
        stream.write(b'<?xml version')
        raise OSError(28, 'No space left on device')


def test_failed_writes_keep_the_good_file(data_path, monkeypatch):
    ds = saved_store(data_path, 'precious')
    good = read(data_path)

    ds.tasks.new('unsaved')
    monkeypatch.setattr(ds, 'generate_xml', DiskFullTree)
    ds.save(data_path)
    ds.save(data_path)  # disk still full

    assert read(data_path) == good
    assert not os.path.exists(data_path + '__')
    assert not os.path.exists(data_path + '.tmp')


def test_serialization_error_keeps_the_good_file(data_path, monkeypatch):
    ds = saved_store(data_path, 'precious')
    good = read(data_path)

    def broken_xml():
        raise ValueError('All strings must be XML compatible')

    monkeypatch.setattr(ds, 'generate_xml', broken_xml)
    with pytest.raises(ValueError):
        ds.save(data_path)

    assert read(data_path) == good


def test_save_is_flushed_to_disk_and_leaves_no_temp_file(data_path,
                                                        monkeypatch):
    synced = []
    real_fsync = os.fsync
    monkeypatch.setattr(os, 'fsync',
                        lambda fd: synced.append(fd) or real_fsync(fd))

    saved_store(data_path, 'one')

    assert synced
    assert not os.path.exists(data_path + '.tmp')
    assert not os.path.exists(data_path + '__')
    assert titles_in(data_path) == (['one'], {})
