# -----------------------------------------------------------------------------
# Getting Things GNOME! - a personal organizer for the GNOME desktop
# Copyright (c) The GTG Team
#
# This program is free software: you can redistribute it and/or modify it under
# the terms of the GNU General Public License as published by the Free Software
# Foundation, either version 3 of the License, or (at your option) any later
# version.
#
# This program is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
# FOR A PARTICULAR PURPOSE. See the GNU General Public License for more
# details.
#
# You should have received a copy of the GNU General Public License along with
# this program.  If not, see <http://www.gnu.org/licenses/>.
# -----------------------------------------------------------------------------

"""The datastore ties together all the basic type stores and backends."""

import gzip
import os
import re
import threading
import logging
import shutil
from datetime import datetime, timedelta
from time import time
import random
import string

from GTG.core.tasks import TaskStore, Task, Filter
from GTG.core.tags import TagStore, Tag
from GTG.core.saved_searches import SavedSearchStore
from GTG.core import firstrun_tasks
from GTG.core.dates import Date
from GTG.backends.backend_signals import BackendSignals
from GTG.backends.generic_backend import GenericBackend
from GTG.core.config import CoreConfig
import GTG.core.info as info
import GTG.core.dirs as dirs
import GTG.core.versioning as versioning

from gi.repository import GObject, GLib # type: ignore[import-untyped]
from lxml import etree as et

from typing import Optional, Dict


log = logging.getLogger(__name__)


class TaskCounts(GObject.Object):
    __gtype_name__ = 'TaskCounts'

    task_count_open = GObject.Property(type=int,default=0)
    task_count_actionable = GObject.Property(type=int,default=0)
    task_count_closed = GObject.Property(type=int,default=0)

    def reset(self) -> None:
        self.task_count_open = 0
        self.task_count_actionable = 0
        self.task_count_closed = 0



class TagStats:

    def __init__(self,tags:TagStore,tasks:TaskStore):
        self.tags = tags
        self.tasks = tasks
        self.stats: dict[str,TaskCounts] = dict()
        self.recalculation_scheduled: bool = False


    def get_by_tag(self,tag:Tag) -> TaskCounts:
        handle = str(tag.id)
        return self.get_by_handle(handle)


    def get_by_handle(self,handle:str) -> TaskCounts:
        """
        Return the task counts based on a tag id as string or a special string.
        Supported special values: 'all','untagged'
        """
        if handle not in self.stats:
            self.stats[handle] = TaskCounts()
        return self.stats[handle]


    def schedule_recalculation(self) -> None:
        """Schedule the recalculation of stats after higher priority events."""
        if self.recalculation_scheduled:
            return
        GLib.idle_add(self._do_recalculate)
        self.recalculation_scheduled = True


    def _do_recalculate(self) -> bool:
        self.recalculate_all()
        self.recalculation_scheduled = False
        return False # see GLib.idle_add


    def recalculate_all(self):
        "Recalculate all stats from scratch."

        for task_count in self.stats.values():
            task_count.reset()

        for h,count in TagStats._count_tasks(self.tasks.filter(Filter.ACTIVE)).items():
            self.get_by_handle(h).task_count_open = count
        for h,count in TagStats._count_tasks(self.tasks.filter(Filter.ACTIONABLE)).items():
            self.get_by_handle(h).task_count_actionable = count
        for h,count in TagStats._count_tasks(self.tasks.filter(Filter.CLOSED)).items():
            self.get_by_handle(h).task_count_closed = count


    @staticmethod
    def _count_tasks(tasklist: list[Task]) -> dict[str,int]:
        count = {'all':len(tasklist),'untagged':0}
        for task in tasklist:

            if not task.tags:
                count['untagged'] += 1

            all_tags = { t for owned_tag in task.tags for t in [owned_tag] + owned_tag.get_ancestors() }
            for tag in all_tags:
                handle = str(tag.id)
                val = count.get(handle, 0)
                count[handle] = val + 1

        return count


class Datastore:

    #: Amount of backups to keep
    BACKUPS_NUMBER = 7


    def __init__(self) -> None:
        self.tasks = TaskStore()
        self.tags = TagStore()
        self.saved_searches = SavedSearchStore()
        self.xml_tree: Optional[et._ElementTree] = None

        self._mutex = threading.Lock()
        self.backends: Dict[str,GenericBackend] = {}
        self._backend_signals = BackendSignals()
        self._backend_signals.connect(
            self._backend_signals.BACKEND_STATE_TOGGLED,
            self._on_backend_state_toggled_persist)

        # When a backup has to be used, this will be filled with
        # info on the backup used
        self.backup_info: Dict[str,str] = {}

        # Flag when turned to true, all pending operation should be
        # completed and then GTG should quit
        self.please_quit = False

        # Count of tasks for each pane and each tag
        self.tag_stats = TagStats(self.tags,self.tasks)
        for event in ['removed','added','parent-change','parent-removed','task-filterably-changed']:
            self.tasks.connect(event, lambda *_: self.tag_stats.schedule_recalculation())
        # Notify backends when a task changes
        def _on_task_changed(_, task):
            for backend in self.backends.values():
                if backend.is_enabled():
                    backend.queue_set_task(task.id)
        self.tasks.connect('task-filterably-changed', _on_task_changed)

        # Notify backends when a task is removed, so local deletions
        # are pushed to the server. base_store.remove() cascades one
        # 'removed' signal per descendant (children first), so every
        # subtask gets its own queue_remove_task without any tree
        # walking here or in the backends.
        def _on_task_removed(_, task):
            for backend in self.backends.values():
                if backend.is_enabled():
                    backend.queue_remove_task(task.id)
        self.tasks.connect('removed', _on_task_removed)

        self.data_path: Optional[str] = None
        self._activate_non_default_backends()


    @property
    def mutex(self) -> threading.Lock:
        return self._mutex


    def load_data(self, data: et._ElementTree) -> None:
        """Load data from an lxml element object."""

        searches_xml = data.find('searchlist')
        tags_xml = data.find('taglist')
        tasks_xml = data.find('tasklist')

        assert searches_xml is not None, "Missing 'searchlist' tag in xml file."
        assert tags_xml is not None, "Missing 'taglist' tag in xml file."
        assert tasks_xml is not None, "Missing 'tasklist' tag in xml file."

        self.saved_searches.from_xml(searches_xml)
        self.tags.from_xml(tags_xml)
        self.tasks.from_xml(tasks_xml, self.tags)

        self.refresh_tag_stats()


    def load_file(self, path: str) -> None:
        """Load data from a file."""

        bench_start = 0.0

        if log.isEnabledFor(logging.DEBUG):
            bench_start = time()

        parser = et.XMLParser(remove_blank_text=True, strip_cdata=False)

        with open(path, 'rb') as stream:
            self.xml_tree = et.parse(stream, parser=parser)
            assert isinstance(self.xml_tree, et._ElementTree), 'Parsing should return an _ElementTree object'
            self.load_data(self.xml_tree)

        if log.isEnabledFor(logging.DEBUG):
            log.debug('Processed file %s in %.2fms',
                      path, (time() - bench_start) * 1000)

        # Store path, so we can call save() on it
        self.data_path = path


    def generate_xml(self) -> et._ElementTree:
        """Generate lxml element object with all data."""

        root = et.Element('gtgData')
        root.set('appVersion', info.VERSION)
        root.set('xmlVersion', '2')

        root.append(self.tags.to_xml())
        root.append(self.saved_searches.to_xml())
        root.append(self.tasks.to_xml())

        return et.ElementTree(root)


    def write_file(self, path: str) -> None:
        """Generate and write xml file."""

        tree = self.generate_xml()

        with open(path, 'wb') as stream:
            tree.write(stream, xml_declaration=True, pretty_print=True,
                       encoding='UTF-8')


    def save(self, path: Optional[str] = None) -> None:
        """Write GTG data file."""

        path = path or self.data_path
        assert path is not None, "Failed to determine save location."
        temp_file = path + '__'
        bench_start = 0.0

        try:
            os.rename(path, temp_file)
        except IOError:
            log.error('Error renaming temp file %r', temp_file)

        if log.isEnabledFor(logging.DEBUG):
            bench_start = time()

        base_dir = os.path.dirname(path)

        try:
            os.makedirs(base_dir, exist_ok=True)
        except IOError as error:
            log.error("Error while creating directories: %r", error)

        try:
            self.write_file(path)
        except (IOError, FileNotFoundError):
            log.error('Could not write XML file at %r', path)
            return


        if log.isEnabledFor(logging.DEBUG):
            log.debug('Saved file %s in %.2fms',
                      path, (time() - bench_start) * 1000)

        try:
            os.remove(temp_file)
        except FileNotFoundError:
            pass

        self.write_backups(path)


    def print_info(self) -> None:
        """Print statistics and information on this datastore."""

        tasks = self.tasks.count()
        initialized = 'Initialized' if tasks > 0 else 'Empty'

        print(f'Datastore [{initialized}]')
        print(f'- Tags: {self.tags.count()}')
        print(f'- Saved Searches: {self.saved_searches.count()}')
        print(f'- Tasks: {self.tasks.count()}')


    def refresh_tag_stats(self) -> None:
        """
        Refresh the number of tasks for each tag.
        """
        self.tag_stats.recalculate_all()


    def get_task_counts(self,tag:Tag) -> TaskCounts:
        """
        Return a bindable object containing task counts for a given tag.
        """
        return self.tag_stats.get_by_tag(tag)


    def get_task_counts_by_handle(self,handle:str) -> TaskCounts:
        return self.tag_stats.get_by_handle(handle)


    def notify_tag_change(self, tags: list[Tag]) -> None:
        """Notify tasks that this tag has changed."""

        for task in self.tasks.lookup.values():
            for tag in tags:
                if tag in task.tags:
                    task.notify('icons')
                    task.notify('row_css')
                    task.notify('tag_colors')
                    task.notify('show_tag_colors')


    def first_run(self, path: str) -> None:
        """Write initial data file."""

        self.xml_tree = firstrun_tasks.generate()
        self.load_data(self.xml_tree)
        self.save(path)


    def do_first_run_versioning(self, filepath: str) -> None:
        """If there is an old file around needing versioning, convert it, then rename the old file."""

        old_path = self.find_old_path(dirs.DATA_DIR)

        if old_path is not None:
            log.warning('Found old file: %r. Running versioning code.', old_path)
            tree = versioning.convert(old_path)
            self.load_data(tree)
            self.save(filepath)
            os.rename(old_path, old_path + '.imported')

        else:
            assert self.data_path is not None, "Save location not set."
            self.first_run(self.data_path)


    def find_old_path(self, datadir: str) -> Optional[str]:
        """Reliably find the old data files."""

        # used by which version?
        path = os.path.join(datadir, 'gtg_tasks.xml')

        if os.path.isfile(path):
            return path

        # used by (at least) 0.3.1-4
        path = os.path.join(datadir, 'projects.xml')

        if os.path.isfile(path):
            return self.find_old_uuid_path(path)

        return None


    def find_old_uuid_path(self, path: str) -> Optional[str]:
        """Find the first backend entry with module='backend_localfile' and return its path."""

        with open(path, 'r') as stream:
            xml_tree = et.parse(stream)

        for backend in xml_tree.findall('backend'):
            module = backend.get('module')
            if module == 'backend_localfile':
                uuid_path: Optional[str] = backend.get('path')
                assert uuid_path is not None, "Missing 'path' propoerty in backend."
                if os.path.isfile(uuid_path):
                    return uuid_path

        return None


    @staticmethod
    def get_backup_path(path: str, i: Optional[int] = None) -> str:
        """Get path of backups which are backup/ directory."""

        dirname, filename = os.path.split(path)
        backup_file = f"{filename}.bak.{i}" if i else filename

        return os.path.join(dirname, 'backup', backup_file)


    def write_backups(self, path: str) -> None:
        backup_name = self.get_backup_path(path)
        backup_dir = os.path.dirname(backup_name)

        # Make sure backup dir exists
        try:
            os.makedirs(backup_dir, exist_ok=True)

        except IOError:
            log.error('Backup dir %r cannot be created!', backup_dir)
            return

        # Cycle backups
        for current_backup in range(self.BACKUPS_NUMBER, 0, -1):
            older = f"{backup_name}.bak.{current_backup}"
            newer = f"{backup_name}.bak.{current_backup - 1}"

            try:
                shutil.move(newer, older)
            except FileNotFoundError:
                pass

        # bak.0 is always a fresh copy of the closed file
        # so that it's not touched in case of not opening next time
        bak_0 = f"{backup_name}.bak.0"
        shutil.copy(path, bak_0)

        # Add daily backup
        today = datetime.today().strftime('%Y-%m-%d')
        daily_backup = f'{backup_name}.{today}.bak'

        if not os.path.exists(daily_backup):
            shutil.copy(path, daily_backup)

        self.archive_old_backups(path)


    # Dated daily backups: gtg_data.xml.2026-08-02.bak
    DAILY_BACKUP_RE = re.compile(r'\.\d{4}-\d{2}-\d{2}\.bak$')

    @staticmethod
    def archive_old_backups(path: str, days: int = 30) -> None:
        """Compress dated daily backups older than X days (#443).

        Instead of deleting history, old daily backups are gzipped in
        place (gzip shrinks the XML to roughly a fifth of its size), keeping a
        space-efficient long-term archive. The compressed copy is read
        back and compared before the original is removed: on any
        failure the plain file is left untouched and will be retried
        on the next run. Archives (.gz) are never removed
        automatically."""

        cutoff = time() - days * 86_400
        backup_dir = os.path.dirname(Datastore.get_backup_path(path))

        try:
            filenames = os.listdir(backup_dir)
        except FileNotFoundError:
            return

        for filename in filenames:
            if not Datastore.DAILY_BACKUP_RE.search(filename):
                continue

            filepath = os.path.join(backup_dir, filename)
            archive_path = filepath + '.gz'

            try:
                if os.stat(filepath).st_mtime >= cutoff:
                    continue

                with open(filepath, 'rb') as plain:
                    original = plain.read()

                with gzip.open(archive_path, 'wb') as archive:
                    archive.write(original)

                # Never delete the plain copy before proving the
                # archive holds the exact same bytes.
                with gzip.open(archive_path, 'rb') as archive:
                    if archive.read() != original:
                        raise IOError('archive verification failed')

                os.remove(filepath)
            except OSError as error:
                log.warning('Could not archive backup %r: %r',
                            filepath, error)

    @staticmethod
    def purge_backups(path: str, days: int = 30) -> None:
        """Remove dated daily backups older than X days.

        Not called automatically anymore: write_backups archives old
        dailies instead of deleting them (#443). Kept as a manual
        cleanup helper. Compressed archives (*.bak.gz) are not
        matched and always survive.

        Only the dated daily backups (*.YYYY-MM-DD.bak) inside the
        backup directory are subject to age-based removal. The rotating
        .bak.0 to .bak.N copies are managed by count in write_backups
        and must survive long periods without opening the app, and the
        data directory itself must never be touched: it can contain
        the pre-migration 0.6 files (gtg_tasks.xml, tags.xml,
        projects.xml) among others."""

        cutoff = time() - days * 86_400
        backup_dir = os.path.dirname(Datastore.get_backup_path(path))

        try:
            filenames = os.listdir(backup_dir)
        except FileNotFoundError:
            return

        for filename in filenames:
            if not Datastore.DAILY_BACKUP_RE.search(filename):
                continue

            filepath = os.path.join(backup_dir, filename)

            try:
                if os.stat(filepath).st_mtime < cutoff:
                    os.remove(filepath)
            except OSError as error:
                log.warning('Could not purge backup %r: %r',
                            filepath, error)


    def find_and_load_file(self, path: str) -> None:
        """Find an XML file to open

        If file could not be opened, try:
            - file__
            - file.bak.0
            - file.bak.1
            - .... until BACKUP_NUMBER

        If file doesn't exist, create a new file."""

        files = [
            path,            # Main file
            path + '__',     # Temp file
        ]

        # Add backup files
        files += [self.get_backup_path(path, i)
                  for i in range(self.BACKUPS_NUMBER)]


        for index, filepath in enumerate(files):
            try:
                log.debug('Opening file %s', filepath)
                self.load_file(filepath)

                timestamp = os.path.getmtime(filepath)
                mtime = datetime.fromtimestamp(timestamp).strftime('%Y-%m-%d')

                # This was a backup. We should inform the user
                if index > 0:
                    self.backup_info = {
                        'name': filepath,
                        'time': mtime
                    }

                # We could open a file, let's stop this loop
                break

            except FileNotFoundError:
                log.debug('File not found: %r. Trying next.', filepath)
                continue

            except PermissionError:
                log.debug('Not allowed to open: %r. Trying next.', filepath)
                continue

            except et.XMLSyntaxError as error:
                log.debug('Syntax error in %r. %r. Trying next.',
                          filepath, error)
                continue

        # We couldn't open any file :(
        if not self.xml_tree:
            try:
                # No data file yet: migrate old-format
                # data if present, otherwise create the
                # first-run file (see #855)
                self.data_path = path
                self.do_first_run_versioning(path)

            except IOError:
                raise SystemError(f'Could not write a file at {path}')


    def purge(self, max_days: int) -> None:
        """Remove closed tasks and unused tags."""

        log.debug("Deleting old tasks")

        today = Date.today()
        for task in self.tasks.data:
            if (today - task.date_closed).days > max_days:
                self.tasks.remove(task.id)

        log.debug("Deleting unused tags")

        for tag in self.tags.data:
            count_open = self.get_task_counts(tag).task_count_open
            count_closed = self.get_task_counts(tag).task_count_closed
            customized = tag.color or tag.icon

            if (count_open + count_closed) == 0 and not customized:
                self.tags.remove(tag.id)


    # --------------------------------------------------------------------------
    # BACKENDS
    # --------------------------------------------------------------------------

    def get_all_backends(self, disabled=False):
        """returns list of all registered backends for this DataStore.

        @param disabled: If disabled is True, attaches also the list of
                disabled backends
        @return list: a list of TaskSource objects
        """
        result = []
        for backend in self.backends.values():
            if backend.is_enabled() or disabled:
                result.append(backend)
        return result


    def get_backend(self, backend_id):
        """
        Returns a backend given its id.

        @param backend_id: a backend id
        @returns GTG.core.datastore.TaskSource or None: the requested backend,
                                                        or None
        """
        if backend_id in self.backends:
            return self.backends[backend_id]
        else:
            return None


    def save_backend_config(self, backend) -> None:
        """Persist a backend's configuration to backends.conf.

        One section per backend, keyed by its pid, which also fixes the
        historical collision where sections were keyed by the module
        name and a second backend of the same type overwrote the first
        (#845). Passwords go through the keyring, courtesy of
        cast_param_type_to_string(). A leftover module-named legacy
        section is dropped so the backend doesn't get loaded twice
        after an upgrade.
        """
        config = CoreConfig()
        params = backend.get_parameters()
        pid = params['pid']
        legacy = backend.get_name()
        section = config.get_backend_config(pid)

        # 1. Move the old section over verbatim. We carry values we
        # can't read -- a password reference is useless to us if the
        # keyring is down, but it's the user's, and dropping it would
        # lose it for good.
        if legacy != pid:
            for key, value in config.get_backend_raw_items(legacy):
                section.set(key, value)

        # 2. Then write what the backend actually holds. Not what it
        # declares: get_saved_backends_list() drops any parameter it
        # can't read, so a declared parameter isn't guaranteed to be
        # there. Whatever we don't write keeps the value moved above.
        section.set('module', legacy)
        for name, value in params.items():
            if name == 'backend':
                continue  # the live object; rebuilt at startup
            param_type = backend.get_parameter_type(name)
            section.set(str(name), backend.cast_param_type_to_string(
                param_type, value))

        # 3. Only now drop the old section.
        if legacy != pid:
            config.delete_backend_config(legacy)

    def _on_backend_state_toggled_persist(self, sender, backend_id):
        """Persist a backend once its enabled state has settled.

        This runs on the main loop (BackendSignals marshals its
        emissions through idle_add), after the quit thread has written
        the final state; persisting directly from set_backend_enabled()
        would race it. It also captures parameter edits, since the
        configuration panel commits them right before toggling the
        state.
        """
        backend = self.backends.get(backend_id)
        if backend is not None:
            self.save_backend_config(backend)

    def register_backend(self, backend_dic):
        """
        Registers a TaskSource as a backend for this DataStore

        @param backend_dic: Dictionary object containing all the
                            parameters to initialize the backend
                            (filename...). It should also contain the
                            backend class (under "backend"), and its
                            unique id (under "pid")
        """
        if "backend" in backend_dic:
            if "pid" not in backend_dic:
                log.error("registering a backend without pid.")
                return None
            backend = backend_dic["backend"]
            first_run = backend_dic["first_run"]

            # Checking that is a new backend
            if backend.get_id() in self.backends:
                log.error("registering already registered backend")
                return None


            backend.register_datastore(self)

            if first_run:
                backend.this_is_the_first_run(None)

            self.backends[backend.get_id()] = backend
            # we notify that a new backend is present
            self._backend_signals.backend_added(backend.get_id())
            # saving the backend in the correct dictionary (backends for
            # enabled backends, disabled_backends for the disabled ones)
            # this is useful for retro-compatibility
            if GenericBackend.KEY_ENABLED not in backend_dic:
                backend.set_parameter(GenericBackend.KEY_ENABLED, True)
            if GenericBackend.KEY_DEFAULT_BACKEND not in backend_dic:
                backend.set_parameter(GenericBackend.KEY_DEFAULT_BACKEND, True)
            if first_run:
                self.save_backend_config(backend)
            # if it's enabled, we initialize it
            if backend.is_enabled():
                self._backend_startup(backend)
                # backend.initialize()
                # Filling the backend
                # Doing this at start is more efficient than
                # after the GUI is launched
                # backend.start_get_tasks()

            return backend
        else:
            log.error("Tried to register a backend without a pid")


    def _activate_non_default_backends(self):
        """
        Non-default backends have to wait until the default loads before
        being  activated. This function is called after the first default
        backend has loaded all its tasks.

        @param sender: not used, just here for signal compatibility
        """

        for backend in self.backends.values():
            if backend.is_enabled():
                self._backend_startup(backend)


    def _backend_startup(self, backend):
        """
        Helper function to launch a thread that starts a backend.

        @param backend: the backend object
        """

        def __backend_startup(self, backend):
            """
            Helper function to start a backend

            @param backend: the backend object
            """
            backend.initialize()
            backend.start_get_tasks()
            self.flush_all_tasks(backend.get_id())

        thread = threading.Thread(target=__backend_startup,
                                  args=(self, backend))
        thread.setDaemon(True)
        thread.start()


    def sync_now(self, backend_id=None):
        """
        Trigger an immediate synchronization cycle on remote backends,
        without waiting for the next periodic import.

        @param backend_id: if given, only that backend is synced.
        """

        for backend in self.backends.values():
            if backend_id and backend.get_id() != backend_id:
                continue
            if not backend.is_enabled():
                continue
            # Only remote (periodic import) backends can be forced.
            # The local file backend syncs continuously and is skipped.
            if not hasattr(backend, 'do_periodic_import'):
                continue

            def __sync_now(self, backend):
                backend.start_get_tasks()
                self.flush_all_tasks(backend.get_id())

            thread = threading.Thread(target=__sync_now,
                                      args=(self, backend))
            thread.setDaemon(True)
            thread.start()


    def set_backend_enabled(self, backend_id, state):
        """
        The backend corresponding to backend_id is enabled or disabled
        according to "state".
        Disable:
        Quits a backend and disables it (which means it won't be
        automatically loaded next time GTG is started)
        Enable:
        Reloads a disabled backend. Backend must be already known by the
        Datastore

        @param backend_id: a backend id
        @param state: True to enable, False to disable
        """
        if backend_id in self.backends:
            backend = self.backends[backend_id]
            current_state = backend.is_enabled()
            if current_state is True and state is False:
                # we disable the backend
                # FIXME!!!
                threading.Thread(target=backend.quit,
                                 kwargs={'disable': True}).start()
            elif current_state is False and state is True:
                self._backend_startup(backend)


    def remove_backend(self, backend_id):
        """
        Removes a backend, and forgets it ever existed.

        @param backend_id: a backend id
        """
        if backend_id in self.backends:
            backend = self.backends[backend_id]
            if backend.is_enabled():
                self.set_backend_enabled(backend_id, False)
            # FIXME: to keep things simple, backends are not notified that they
            #       are completely removed (they think they're just
            #       deactivated). We should add a "purge" call to backend to
            #       let them know that they're removed, so that they can
            #       remove all the various files they've created. (invernizzi)

            # we notify that the backend has been deleted
            self._backend_signals.backend_removed(backend.get_id())
            del self.backends[backend_id]
            CoreConfig().delete_backend_config(
                backend.get_parameters()['pid'])


    def backend_change_attached_tags(self, backend_id, tag_names):
        """
        Changes the tags for which a backend should store a task

        @param backend_id: a backend_id
        @param tag_names: the new set of tags. This should not be a tag object,
                          just the tag name.
        """
        backend = self.backends[backend_id]
        backend.set_attached_tags(tag_names)
        self.save_backend_config(backend)


    def flush_all_tasks(self, backend_id):
        """
        This function will cause all tasks to be checked against the backend
        identified with backend_id. If tasks need to be added or removed, it
        will be done here.
        It has to be run after the creation of a new backend (or an alteration
        of its "attached tags"), so that the tasks which are already loaded in
        the Tree will be saved in the proper backends

        @param backend_id: a backend id
        """

        def _internal_flush_all_tasks():
            backend = self.backends[backend_id]
            for task in self.tasks.data:
                if self.please_quit:
                    break
                backend.queue_set_task(task.id)
        t = threading.Thread(target=_internal_flush_all_tasks)
        t.start()
        self.backends[backend_id].start_get_tasks()


    # --------------------------------------------------------------------------
    # TESTING AND UTILS
    # --------------------------------------------------------------------------

    def fill_with_samples(self, tasks_count: int) -> None:
        """Fill the Datastore with sample data."""

        def random_date(start: Optional[datetime] = None):
            start = start or datetime.now()
            end = start + timedelta(days=random.randint(1, 365 * 5))

            return start + (end - start)


        def random_boolean() -> bool:
            return bool(random.getrandbits(1))


        def random_word(length: int) -> str:
            letters = string.ascii_lowercase
            return ''.join(random.choice(letters) for _ in range(length))


        if tasks_count == 0:
            return


        tags_count = random.randint(tasks_count // 10, tasks_count)
        search_count = random.randint(0, tasks_count // 10)
        task_sizes = [random.randint(0, 200) for _ in range(10)]
        randint = random.randint
        tag_words = [random_word(randint(2, 14)) for _ in range(tags_count)]

        # Generate saved searches
        for _ in range(search_count):
            name = random_word(randint(2, 10))
            query = random_word(randint(2, 10))
            self.saved_searches.new(name, query)

        # Generate tags
        for tag_name in tag_words:
            tag = self.tags.new(tag_name)
            tag.actionable = random_boolean()
            tag.color = self.tags.generate_color()


        # Parent the tags
        for tag in self.tags.data:
            if bool(random.getrandbits(1)):
                parent = random.choice(self.tags.data)

                if tag.id == parent.id:
                    continue

                self.tags.parent(tag.id, parent.id)


        # Generate tasks
        for _ in range(tasks_count):
            title = ''
            content = ''
            content_size = random.choice(task_sizes)

            for _ in range(random.randint(1, 15)):
                word = random_word(randint(4, 20))

                if word in tag_words:
                    word = '@' + word

                title += word + ' '

            task = self.tasks.new(title)

            for _ in range(random.randint(0, 10)):
                tag = self.tags.find(random.choice(tag_words))
                task.add_tag(tag)

            if random_boolean():
                task.toggle_active()

            if random_boolean():
                task.toggle_dismiss()

            for _ in range(random.randint(0, content_size)):
                word = random_word(randint(4, 20))

                if word in tag_words:
                    word = '@' + word

                content += word + ' '
                content += '\n' if random_boolean() else ''

            task.content = content

            if random_boolean():
                task.date_start = random_date()

            if random_boolean():
                task.date_due = Date(random_date())


        # Parent the tasks
        for task in self.tasks.data:
            if bool(random.getrandbits(1)):
                parent = random.choice(self.tasks.data)

                if task.id == parent.id:
                    continue

                self.tasks.parent(task.id, parent.id)
