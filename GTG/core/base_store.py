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

"""Base for all store classes."""


from gi.repository import GObject, GLib # type: ignore[import-untyped]

from uuid import UUID
import logging
import re
import threading

from lxml.etree import _Element
from typing import Dict, Optional, TypeVar, Generic
from typing_extensions import Self


log = logging.getLogger(__name__)

S = TypeVar('S',bound='StoreItem')

# Characters XML 1.0 cannot hold. lxml refuses them with ValueError, which
# would make every save fail (e.g. a form feed pasted into a title).
_XML_ILLEGAL = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]')


def xml_text(value: str) -> str:
    """Return value without the characters XML cannot store."""
    return _XML_ILLEGAL.sub('', value)


class StoreItem(GObject.Object):
    """Base class for items in BaseStore."""

    __gtype_name__ = 'gtg_StoreItem'


    def __init__(self,id: UUID):
        self.id: UUID = id
        self.parent: Optional[Self] = None
        self.children: list[Self] = []
        super().__init__()


    @GObject.Property(type=int)
    def children_count(self) -> int:
        """Read only property."""
        return len(self.children)


    @GObject.Property(type=bool, default=False)
    def has_children(self) -> bool:
        return len(self.children) > 0


    def add_child(self,child:Self):
        """Add an item as child if not yet present."""
        if child in self.children:
            return
        self.children.append(child)
        self.notify('children_count')
        if len(self.children) == 1:
            self.notify('has_children')


    def remove_child(self,child:Self):
        """Remove a child item if present."""
        if child not in self.children:
            return
        self.children.remove(child)
        self.notify('children_count')
        if len(self.children) == 0:
            self.notify('has_children')


    def get_ancestors(self) -> list[Self]:
        """Return all ancestors of this tag"""
        ancestors: list[Self] = []
        here = self
        while here.parent:
            here = here.parent
            ancestors.append(here)
        return ancestors


    def is_parentable_to(self, target) -> bool:
        """Check for parenting an item to its own descendant or to itself."""
        return self != target and self not in target.get_ancestors()



class BaseStore(GObject.Object,Generic[S]):
    """Base class for data stores."""


    def __init__(self) -> None:
        self.lookup: Dict[UUID, S] = {}
        self.data: list[S] = []

        super().__init__()

    # --------------------------------------------------------------------------
    # BASIC MANIPULATION
    # --------------------------------------------------------------------------

    def _emit(self, signal: str, *args) -> None:
        """Emit a store signal, marshalled to the main loop when needed.

        These stores are GObject-based and their signals fire
        synchronously; sidebar counters and list models react on the
        spot. GTK 4 is not thread-safe, so when a background worker
        (e.g. a backend's sync thread) mutates the store, emitting from
        that thread reaches GTK off the main loop and can raise a
        GLib ref-count assertion or segfault (#1279). Defer to the main
        loop with idle_add in that case; on the main thread, emit
        directly so existing callers keep their synchronous behaviour.
        """
        if threading.current_thread() is threading.main_thread():
            self.emit(signal, *args)
        else:
            GLib.idle_add(self.emit, signal, *args)

    def new(self) -> S:
        """Creates a new item in the store.
        NOTE: Subclasses may override the signature of this method.
        """
        raise NotImplementedError


    def get(self, key: UUID) -> S:
        """Get an item by id."""

        return self.lookup[key]


    def add(self, item: S, parent_id: Optional[UUID] = None) -> None:
        """Add an existing item to the store."""

        if item.id in self.lookup.keys():
            log.warning('Failed to add item with id %s, already added!',
                        item.id)
            raise KeyError

        if parent_id and parent_id not in self.lookup:
            log.warning(('Failed to add item with id %s to parent %s, '
                         'parent not found!'), item.id, parent_id)
            raise KeyError

        if parent_id:
            self.lookup[parent_id].add_child(item)
            item.parent = self.lookup[parent_id]
        else:
            self.data.append(item)

        self.lookup[item.id] = item
        self._emit('added', item)
        log.debug('Added %s', item)


    @GObject.Signal(name='added', arg_types=(object,))
    def add_signal(self, *_):
        """Signal to emit when adding a new item."""


    @GObject.Signal(name='removed', arg_types=(object,))
    def remove_signal(self, *_):
        """Signal to emit when removing a new item."""


    @GObject.Signal(name='parent-change', arg_types=(object, object))
    def parent_change_signal(self, *_):
        """Signal to emit when an item parent changes."""


    @GObject.Signal(name='parent-removed', arg_types=(object, object))
    def parent_removed_signal(self, *_):
        """Signal to emit when an item's parent is removed."""


    def remove(self, item_id: UUID) -> None:
        """Remove an existing item from the store."""

        item = self.lookup[item_id]
        parent = item.parent
        children_ids = [ c.id for c in item.children ]

        for cid in children_ids:
            self.remove(cid)

        if parent:
            parent.remove_child(item)
        else:
            self.data.remove(item)
        del self.lookup[item_id]

        self._emit('removed', item)


    def batch_remove(self,item_ids: list[UUID]) -> None:
        """Remove multiple items, ensuring nothing gets deleted twice"""
        for key in item_ids:
            if key in self.lookup:
                self.remove(key)


    # --------------------------------------------------------------------------
    # PARENTING
    # --------------------------------------------------------------------------

    def parent(self, item_id: UUID, parent_id: UUID) -> None:
        """Add a child to an item."""

        if item_id not in self.lookup:
            raise KeyError("item_id is not in store: "+str(item_id))
        if parent_id not in self.lookup:
            raise KeyError("parent_id is not in store: "+str(parent_id))

        item = self.lookup[item_id]

        if item.parent is not None:
            if item.parent.id == parent_id:
                return
            # Multi-parenting is not supported in the new core, but real
            # 0.6 data files can claim the same task as subtask of
            # several parents (#1307). Honoring the second claim used to
            # overwrite item.parent and leave the child in several
            # children lists at once, an inconsistent tree. The first
            # parent wins; moving an item requires unparent() first, as
            # every UI call site already does.
            log.warning('Refusing to parent %s to %s: already a child of '
                        '%s (first parent wins, see #1307)',
                        item_id, parent_id, item.parent.id)
            return

        item.parent = self.lookup[parent_id]

        try:
            self.data.remove(item)
        except ValueError:
            log.error("item not found in data: " + str(item_id))

        self.lookup[parent_id].add_child(item)
        self._emit('parent-change', item, self.lookup[parent_id])


    def unparent(self, item_id: UUID) -> None:
        """Remove child item from its parent (if exists)."""
        if item_id not in self.lookup:
            raise KeyError("item_id is not in store: "+str(item_id))
        if self.lookup[item_id].parent is None:
            return

        child = self.lookup[item_id]
        parent = child.parent
        assert parent is not None

        parent.remove_child(child)
        self.data.append(child)
        child.parent = None

        self._emit('parent-removed',child,parent)


    # --------------------------------------------------------------------------
    # SERIALIZING
    # --------------------------------------------------------------------------

    def from_xml(self, xml: _Element) -> None:
        """Load data from XML.
        NOTE: Subclasses may override the signature of this method.
        """
        raise NotImplementedError


    def to_xml(self) -> _Element:
        raise NotImplementedError


    # --------------------------------------------------------------------------
    # UTILITIES
    # --------------------------------------------------------------------------

    def count(self, root_only: bool = False) -> int:
        """Count all the items in the store."""

        if root_only:
            return len(self.data)
        else:
            return len(self.lookup)


    def refresh_lookup_cache(self) -> None:
        """Refresh lookup cache."""

        def add_children(nodes) -> None:
            """Recursively add children to lookup."""

            for n in nodes:
                self.lookup[n.id] = n

                if n.children:
                    add_children(n.children)


        self.lookup.clear()
        add_children(self.data)


    def print_list(self) -> None:
        """Print the entre list of items."""

        print(self)

        for node in self.lookup.values():
            print(f'- {node}')


    def print_tree(self) -> None:
        """Print the all the items as a tree."""

        def recursive_print(tree: list, indent: int) -> None:
            """Inner print function. """

            tab =  '   ' * indent if indent > 0 else ''

            for node in tree:
                print(f'{tab} └ {node}')

                if node.children:
                    recursive_print(node.children, indent + 1)

        print(self)
        recursive_print(self.data, 0)
