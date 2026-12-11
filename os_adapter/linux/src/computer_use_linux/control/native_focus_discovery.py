# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Read-only AT-SPI focus discovery shared by observation and input guards.

Returns native objects with live parent-path evidence. Events and Collection
matches are candidates, not permissions to input. Unrelated subtrees are no
longer traversed after narrowing to a focused branch. This helper has no
preparation, dispatch, retry, or persistent recipient-state ownership.
"""

from computer_use_linux.contracts.protocol import Failure, require


class _InitialProbeBudget(Failure):
    """Discovery exhausted its own node budget, not the request."""


class NativeFocusConflict(Failure):
    """Known independent native objects both claim current focus."""


class _ProviderSearchIncomplete(Exception):
    """The provider's answers cannot complete the search; the tree walk decides."""


class _ProviderStepsSpent(_ProviderSearchIncomplete):
    """The step budget ended before a child position; the client reads on from it."""


class NativeFocusDiscovery:
    SEARCH_NODES = 1024
    # A container that manages its descendants may report far more children
    # than it holds (a spreadsheet table reports up to 2**31 - 1 cells), and
    # each child read creates one in the provider. No search of the window,
    # by the provider or by the tree walk, enters such a container with more
    # children than this while it is not focused. Only the walk of a control
    # the caller named, or a search that starts at the container itself,
    # reads its children, SEARCH_NODES objects at most. at-spi2-core 2.50 and
    # later read at most the same number of children of one object in a
    # provider query.
    MANAGED_CHILDREN = 65536
    # Each provider query and each later sibling read while resuming counts.
    # Past this budget the client reads on from the provider's position.
    RESUME_STEPS = 256
    _TEXT_RECEIVER_ROLES = frozenset(("entry", "text", "password text"))

    def __init__(self, ax, root, ctx):
        self.ax, self.root, self.ctx = ax, root, ctx
        self.objects, self.search_seen = {}, set()
        self.candidate_seen, self.source = False, "tree"
        self._provider_searched, self._resume_exhausted = set(), False
        self._provider_complete, self._oversized_met, self._named_read = False, False, 0

    def _key(self, obj):
        # GObject identity is native proxy identity. Keep every compared proxy
        # alive for this primitive: a released parent can otherwise be wrapped
        # again at a different address and look like an independent scope.
        key = self.ax.native_key(obj)
        self.objects[key] = obj
        return key

    def _hidden(self, obj, states=None):
        states = self._states(obj) if states is None else states
        return not (
            states.contains(self.ax.atspi.StateType.SHOWING) or states.contains(self.ax.atspi.StateType.VISIBLE)
        )

    def focus_path(self, obj):
        path = self._path(obj)
        # Providers may leave FOCUSED on children of a closed popup or hidden
        # panel. SHOWING includes ancestor visibility in the AT-SPI contract;
        # VISIBLE keeps potentially visible/partly occluded scopes available.
        return None if any(self._hidden(self.objects[key]) for key in path) else path

    def _call(self, name, obj, *args):
        return self.ax.call(getattr(self.ax.atspi.Accessible, name), obj, *args)

    def _states(self, obj):
        self.ax.live(obj)
        states = self._call("get_state_set", obj)
        require(states is not None, "The native keyboard recipient state is unavailable.", "input_unavailable")
        return states

    def is_focused(self, obj):
        return self._states(obj).contains(self.ax.atspi.StateType.FOCUSED)

    def text_receiver_terminal(self, obj):
        """Recognize the focused text control itself, not a focus container.

        Only a focused, editable text control can end the search without
        enumerating annotations. Composite and unclassified roles can expose
        the same Text interfaces while a descendant holds the keyboard focus.
        """
        try:
            if self._call("get_role_name", obj) not in self._TEXT_RECEIVER_ROLES:
                return False
            interfaces = self._call("get_interfaces", obj)
            if (
                not isinstance(interfaces, (list, tuple))
                or "Document" in interfaces
                or not any(interface in interfaces for interface in ("Text", "EditableText"))
            ):
                return False
            states = self._states(obj)
        except self.ax.glib.Error:
            # Missing optional endpoint evidence retains the bounded discovery
            # route; it never grants a receiver or suppresses request expiry.
            self.ctx.check()
            return False
        flags = self.ax.atspi.StateType
        read_only = getattr(flags, "READ_ONLY", None)
        return (
            states.contains(flags.FOCUSED)
            and states.contains(flags.EDITABLE)
            and not states.contains(flags.MANAGES_DESCENDANTS)
            and (read_only is None or not states.contains(read_only))
        )

    def _path(self, obj):
        root_key = self._key(self.root)
        keys, current = [], obj
        for _ in range(128):
            if current is None:
                break
            self.ax.live(current)
            key = self._key(current)
            if key in keys:
                break
            keys.append(key)
            if key == root_key:
                return tuple(keys)
            current = self._call("get_parent", current)
        raise Failure("The keyboard recipient no longer belongs to the original working window.", "stale_target")

    def _collection(self):
        self._provider_complete = False
        if "Collection" not in self._call("get_interfaces", self.root):
            return None
        a = self.ax.atspi
        states = a.StateSet()
        states.add(a.StateType.FOCUSED)
        # The provider runs a query in its own process, in document order, and
        # continues after the client's call timeout. Asking for one match does
        # not bound it: the provider reads the children of every object on its
        # way, including each cell of a table that manages its descendants.
        # The query therefore also stops at the first container that manages
        # its descendants, and the search resumes around that container.
        states.add(a.StateType.MANAGES_DESCENDANTS)
        match = a.CollectionMatchType.ALL
        rule = a.MatchRule.new(states, a.CollectionMatchType.ANY, {}, match, [], match, [], match, False)
        try:
            try:
                found = self._provider_search(self.root, rule, iter(range(self.RESUME_STEPS)))
            except _ProviderStepsSpent as stop:
                # The provider had searched everything before this position.
                found = self._read_on(*stop.args)
            self._provider_complete = found is None
        except (_ProviderSearchIncomplete, Failure) as error:
            if isinstance(error, Failure) and error.code in ("cancelled", "deadline_exceeded"):
                raise
            self.ax.ctx.check()
            # The bounded tree walk decides, as when no object is focused.
            found = None
        # The result is a candidate; live state and scope still guard
        # delivery, and known independent focused objects remain conflicts.
        return [self.root] if found is None else [self.root, found]

    def _provider_search(self, scope, rule, steps):
        """Return the first FOCUSED object below scope in document order, or None.

        The provider searches; after each unfocused container that manages its
        descendants, the search resumes with the container's later siblings,
        then with those of each ancestor up to scope.
        """
        node = self._first_match(scope, rule, steps)
        if node is None:
            self._provider_searched.add(self._key(scope))
            return None
        flags = self.ax.atspi.StateType
        states = self._states(node)
        if states.contains(flags.FOCUSED):
            return node
        if not self._passes_over(node, states):
            found = self._provider_search(node, rule, steps)
            if found is not None:
                return found
        scope_key = self._key(scope)
        for _ in range(128):
            place = self._place(node)
            if place is None:
                break
            parent, index, count = place
            for position in range(index + 1, count):
                self._step(steps, parent, position)
                sibling = self._call("get_child_at_index", parent, position)
                if sibling is None:
                    raise _ProviderSearchIncomplete()
                states = self._states(sibling)
                if states.contains(flags.FOCUSED):
                    return sibling
                if not self._passes_over(sibling, states):
                    found = self._provider_search(sibling, rule, steps)
                    if found is not None:
                        return found
            if self._key(parent) == scope_key:
                self._provider_searched.add(scope_key)
                return None
            node = parent
        # Parents that do not lead back to scope leave the later siblings unknown.
        raise _ProviderSearchIncomplete()

    def _place(self, obj):
        """Return obj's parent, obj's index in it and the parent's child count, or None.

        A resumed search starts after this index, so the parent has to hold
        obj there. A toolkit can report another index: GTK 3 gives the content
        box of a dialog with a header bar index 0, where the header bar is.
        Starting after such an index searches siblings twice or passes over
        them. The place is then looked for among the parent's first
        RESUME_STEPS children, and stays unknown when it is not there.
        """
        parent = self._call("get_parent", obj)
        count = None if parent is None else self._call("get_child_count", parent)
        # pylint: disable-next=unidiomatic-typecheck
        if type(count) is not int or not 0 < count <= 2147483647:
            return None
        key, reported = self._key(obj), self._call("get_index_in_parent", obj)
        # pylint: disable-next=unidiomatic-typecheck
        first = [reported] if type(reported) is int and 0 <= reported < count else []
        for index in (*first, *(index for index in range(min(count, self.RESUME_STEPS)) if index not in first)):
            child = self._call("get_child_at_index", parent, index)
            if child is not None and self._key(child) == key:
                return parent, index, count
        return None

    def _first_match(self, scope, rule, steps):
        self._step(steps, scope, 0)
        a = self.ax.atspi
        # Request the first match alone. Looking for more matches can exhaust
        # huge virtual content when only one control is focused.
        matches = self.ax.call(a.Collection.get_matches, scope, rule, a.CollectionSortOrder.CANONICAL, 1, True)
        require(
            matches is not None and len(matches) <= 1,
            "The native focused-object query is incomplete.",
            "input_unavailable",
        )
        return matches[0] if matches else None

    def _step(self, steps, parent, index):
        if next(steps, None) is None:
            self._resume_exhausted = True
            raise _ProviderStepsSpent(parent, index)

    def _read_on(self, parent, index):
        """Return the first FOCUSED object from a child position on, in document order, or None.

        The client reads what the provider's steps did not reach: the children
        of parent from index, then the later siblings of each ancestor up to
        the window. It answers as the provider's search does. Its nodes are
        counted apart from the tree walk's: when it finds no focused object,
        or more nodes than it may read, the tree walk still has all of its
        own, as if the client had not read on.
        """
        levels, root_key = [], self._key(self.root)
        for _ in range(128):
            count = self._call("get_child_count", parent)
            # pylint: disable-next=unidiomatic-typecheck
            if type(count) is not int or not 0 <= index <= count <= 2147483647:
                break
            levels.append(self._children(parent, count, index))
            if self._hidden(parent):
                levels.clear()
            if self._key(parent) == root_key:
                rest = self._walk(pending=levels[::-1], counted=set())
                return next((obj for obj in rest if self.is_focused(obj)), None)
            place = self._place(parent)
            if place is None:
                break
            parent, index = place[0], place[1] + 1
        # Parents that do not lead back to the window leave the position unknown.
        raise _ProviderSearchIncomplete()

    def _unbounded(self, obj, states, count=None):
        """An unfocused container that manages more children than a search can read in full."""
        flags = self.ax.atspi.StateType
        if not states.contains(flags.MANAGES_DESCENDANTS) or states.contains(flags.FOCUSED):
            return False
        count = self._call("get_child_count", obj) if count is None else count
        # pylint: disable-next=unidiomatic-typecheck
        return type(count) is not int or not 0 <= count <= self.MANAGED_CHILDREN

    def _passes_over(self, obj, states, count=None):
        """Record and report that a search leaves obj, an oversized container, unread.

        Only after one was passed over does the walk of a named control have
        anything to add to the search of the window.
        """
        if not self._unbounded(obj, states, count):
            return False
        self._oversized_met = True
        return True

    def _children(self, obj, count, start=0):
        for index in range(start, count):
            child = self._call("get_child_at_index", obj, index)
            require(child is not None, "The native focused-object search is incomplete.", "input_unavailable")
            yield child

    def _tree(self, subtree, addressed):
        """The bounded tree walk, and the walk of the control the caller named for input.

        The search of the window reads no oversized container; the walk of a
        named control does. That walk comes once the window is known to hold
        no focused object elsewhere: before the tree walk when the provider's
        search was complete, since the tree walk would first spend its nodes
        on the objects that search covered, and after the tree walk otherwise.
        """
        walks = [self._walk(subtree)]
        if addressed is not None:
            walks.insert(0 if subtree is None and self._provider_complete else 1, self._named(addressed))
        for walk in walks:
            yield from walk

    def _named(self, addressed):
        # Decided when its turn comes: the tree walk before it may be the
        # first to meet an oversized container.
        if self._oversized_met:
            yield from self._unfailing(self._walk(addressed, named=True))

    def _unfailing(self, walk):
        """Reads that add to the search of the window: a failed one leaves its result as it was."""
        try:
            yield from walk
        except (Failure, self.ax.glib.Error) as error:
            if isinstance(error, Failure) and error.code in ("cancelled", "deadline_exceeded"):
                raise
            self.ax.ctx.check()

    def _walk(self, root=None, pending=None, named=False, counted=None):
        if pending is None:
            pending = [iter((self.root if root is None else root,))]
        seen, oversized = set(), []
        counted = self.search_seen if counted is None else counted
        while pending:
            if named and self._named_read >= self.SEARCH_NODES:
                # The walk of a named control has its own allowance, apart
                # from the nodes of the search of the window, since no number
                # of reads covers an oversized container. Each object read
                # counts, already known or not, and the walk ends without
                # failing after SEARCH_NODES of them.
                return
            try:
                obj = next(pending[-1])
            except StopIteration:
                pending.pop()
                continue
            key = self._key(obj)
            if named:
                self._named_read += 1
            # Budget fallback spends its nodes on unfinished scopes. A failed
            # read or a completed query with no focus still gets the full walk,
            # and so does a named control: the provider's search of a scope
            # passed over the oversized containers in it.
            elif self._resume_exhausted and key in self._provider_searched:
                continue
            if key in seen:
                continue
            seen.add(key)
            if not named:
                counted.add(key)
                if len(counted) > self.SEARCH_NODES:
                    raise _InitialProbeBudget(
                        "The native focused-object search exceeded its initial budget.", "input_unavailable"
                    )
            states = self._states(obj)
            if self._hidden(obj, states):
                continue
            # The search of the window reads each object's state again. The
            # walk of a named control hands over the focused ones alone.
            if not named or states.contains(self.ax.atspi.StateType.FOCUSED):
                yield obj
            count = self._call("get_child_count", obj)
            require(
                # Exact types preserve scalar validation and identity contracts.
                # pylint: disable-next=unidiomatic-typecheck
                type(count) is int and 0 <= count <= 2147483647,
                "The native focused-object search is incomplete.",
                "input_unavailable",
            )
            if self._passes_over(obj, states, count):
                # Passed over, so that it cannot keep the walk from a receiver
                # elsewhere. The walk of a named control reads its children
                # once the rest of that control is read, and so does a search
                # that starts at the container itself.
                if named or obj is root:
                    oversized.append(self._children(obj, count))
                continue
            # Fetch one sibling only when it is needed. Prefetching every
            # child can exhaust the probe before yielding even its first
            # focused editor, despite stopping unrelated subtrees later.
            pending.append(self._children(obj, count))
        for children in oversized:
            yield from self._unfailing(self._walk(pending=[children], named=True))

    def discover(self, *, probe=False, subtree=None, terminal=None, addressed=None):
        """Return the current focused object and its path up to the window, or (None, ()).

        probe keeps searching when a focus event already names a candidate.
        subtree limits the search to one control. terminal ends it at a
        focused object that needs no look below it. addressed is the control
        the caller's input names: when the search of the window finds no
        focused object, that control is walked too, with the oversized
        containers in it.
        """
        candidates = {}
        root_key = self._key(self.root)
        # Events are candidates, not state authority. A later notification
        # from an unfocused container must not erase the actual recipient.
        for event in reversed(tuple(getattr(self.ax, "focus_events", {}).values())):
            if self._key(event) == root_key:
                continue
            try:
                if self.is_focused(event):
                    path = self.focus_path(event)
                    if path is not None and self.is_focused(event):
                        candidates[self._key(event)] = event, path
                        self.candidate_seen = True
            except (Failure, self.ax.glib.Error):
                self.ax.ctx.check()
        if candidates and not probe:
            self.source = "event"
            return self._unique(candidates)
        if candidates:
            self._unique(candidates)  # Known independent focus is already a conflict.
        try:
            sources = None if subtree is not None else self._collection()
        except self.ax.glib.Error:
            self.ax.ctx.check()
            sources = None
        self.source = "tree" if sources is None else "collection"
        sources = self._tree(subtree, addressed) if sources is None else sources
        narrowed = set()
        try:
            while True:
                matched = False
                for obj in sources:
                    key = self._key(obj)
                    if key == root_key or not self.is_focused(obj):
                        continue
                    if key not in candidates:
                        try:
                            path = self.focus_path(obj)
                        except (Failure, self.ax.glib.Error) as error:
                            raise Failure(
                                "The focused candidate has no confirmed working-window path: " + str(error),
                                "stale_target"
                                if isinstance(error, Failure) and error.code == "stale_target"
                                else "input_unavailable",
                            ) from error
                        if path is None:
                            continue
                        candidates[key] = obj, path
                        self.candidate_seen = True
                    matched = True
                    if terminal is not None and terminal(obj):
                        # A query may have enough evidence at this focused
                        # object. Its descendants are not completeness gates.
                        # Retain every already known focused candidate when
                        # checking uniqueness, including descendant editors.
                        return self._unique(candidates)
                    if self.source == "tree" and key not in narrowed:
                        # Find the focused descendant as screen readers do,
                        # then narrow to that native subtree. Some toolkits
                        # mark both a focus scope and its actual editor; keep
                        # descending there, never resume the unrelated window
                        # census after a live recipient has been established.
                        narrowed.add(key)
                        sources = self._walk(obj)
                        break
                else:
                    if self.source == "collection" and not matched:
                        # A provider may return a retained focus in a closed
                        # popup as its first match. It is not the current
                        # recipient; use the same bounded, visibility-aware
                        # tree discovery rather than accepting that match.
                        self.source, sources = "tree", self._tree(subtree, addressed)
                        continue
                    break
        except NativeFocusConflict:
            raise
        except (Failure, self.ax.glib.Error) as error:
            if candidates:
                raise Failure(
                    "The initial focused-object evidence became incomplete: " + str(error), "input_unavailable"
                ) from error
            raise
        # Some toolkits mark both a focus container and its descendant. Keep
        # the unique deepest live object only if every other candidate is on
        # its actual native parent chain; independent candidates are ambiguous.
        if not candidates:
            self.source = "x11"
        return self._unique(candidates)

    @staticmethod
    def _unique(candidates):
        deepest = [value for value in candidates.values() if set(candidates) <= set(value[1])]
        if candidates and len(deepest) != 1:
            raise NativeFocusConflict(
                "The window reports multiple independent keyboard recipients.", "input_unavailable"
            )
        return deepest[0] if deepest else (None, ())
