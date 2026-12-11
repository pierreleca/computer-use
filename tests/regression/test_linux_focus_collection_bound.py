# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Keep the provider's focused-object query out of huge virtual content and resume it around managed containers."""

import importlib
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

# A provider that creates this many virtual children for one query has left
# any bounded search; a spreadsheet's provider would go on until memory ends.
PROVIDER_LIMIT = 10_000


class States(set):
    def contains(self, flag):
        return flag in self


class Node:
    def __init__(self, name, parent=None, *, role="panel", states=("SHOWING", "VISIBLE"), interfaces=()):
        self.name, self.parent, self.role = name, parent, role
        self.children, self.interfaces = [], list(interfaces)
        self.states = States(states)
        if parent is not None:
            parent.children.append(self)


class Virtual(Node):
    """A container managing children that its provider creates on request."""

    def __init__(self, name, parent, count, *, role="table", focused_child=None):
        super().__init__(name, parent, role=role, states=("SHOWING", "VISIBLE", "MANAGES_DESCENDANTS"))
        self.count, self.focused_child = count, focused_child
        self.created = {"provider": 0, "client": 0}

    def child(self, index, *, provider):
        self.created["provider" if provider else "client"] += 1
        if self.created["provider"] > PROVIDER_LIMIT:
            pytest.fail("The provider's focused-object query walked a container's virtual children.")
        states = ("SHOWING", "VISIBLE", "FOCUSED") if index == self.focused_child else ("VISIBLE",)
        cell = Node(f"{self.name}-cell-{index}", role="table cell", states=states)
        cell.parent, cell.index = self, index
        return cell


def child_count(obj):
    return obj.count if isinstance(obj, Virtual) else len(obj.children)


def child_at(obj, index, *, provider=False):
    return obj.child(index, provider=provider) if isinstance(obj, Virtual) else obj.children[index]


def index_in_parent(obj):
    if hasattr(obj, "index"):
        return obj.index
    return -1 if obj.parent is None else obj.parent.children.index(obj)


def provider_matches(scope, rule, _order, count, traverse):
    """The provider's canonical Collection walk below any object: children of matches included."""
    wanted, kind = rule
    found = []

    def matches(obj):
        hits = [flag for flag in wanted if flag in obj.states]
        return len(hits) == len(wanted) if kind == "all" else bool(hits)

    def visit(obj):
        for index in range(child_count(obj)):
            if len(found) >= count:
                return
            child = child_at(obj, index, provider=True)
            if matches(child):
                found.append(child)
            if traverse:
                visit(child)

    visit(scope)
    return found


@pytest.fixture(scope="module")
def native_modules():
    source = Path(__file__).resolve().parents[2] / "os_adapter/linux/src"
    with patch.object(sys, "path", [str(source), *sys.path]):
        return SimpleNamespace(
            sequence=importlib.import_module("computer_use_linux.control.native_sequence_receiver"),
            protocol=importlib.import_module("computer_use_linux.contracts.protocol"),
        )


@pytest.fixture
def window(native_modules):
    root = Node("root", role="frame", interfaces=("Collection",))
    context = native_modules.protocol.Request(time.monotonic() + 5, threading.Event())
    flags = ("FOCUSED", "EDITABLE", "READ_ONLY", "MANAGES_DESCENDANTS", "SHOWING", "VISIBLE")
    atspi = SimpleNamespace(
        Accessible=SimpleNamespace(
            get_state_set=lambda obj: obj.states,
            get_parent=lambda obj: obj.parent,
            get_index_in_parent=index_in_parent,
            get_role_name=lambda obj: obj.role,
            get_interfaces=lambda obj: obj.interfaces,
            get_child_count=child_count,
            get_child_at_index=child_at,
        ),
        StateType=SimpleNamespace(**{flag: flag for flag in flags}),
        StateSet=States,
        CollectionMatchType=SimpleNamespace(ALL="all", ANY="any"),
        CollectionSortOrder=SimpleNamespace(CANONICAL="canonical"),
        MatchRule=SimpleNamespace(new=lambda states, kind, *_: (set(states), kind)),
        Collection=SimpleNamespace(get_matches=provider_matches),
    )
    ax = SimpleNamespace(
        native_key=lambda obj: obj.name,
        live=lambda obj: None,
        call=lambda method, *args: method(*args),
        pump=lambda: None,
        begin=lambda _: None,
        glib=SimpleNamespace(Error=RuntimeError),
        ctx=context,
        focus_events={},
        atspi=atspi,
    )
    backend = SimpleNamespace(
        ax=ax,
        desktop=SimpleNamespace(active=lambda: "x-window", focus_belongs=lambda _: True, keyboard_focus=lambda: 77),
    )
    x_window = SimpleNamespace(key="x-window", accessible=root)

    def capture(target=None, *, pointer_focused=False):
        # App and desktop typing name no control; typing on an element names
        # it, after focusing it with the pointer or not.
        return native_modules.sequence.NativeSequenceReceiver(
            backend,
            x_window,
            context,
            recipients=SimpleNamespace(hint=None),
            obj=target,
            pointer_focused=pointer_focused,
        )

    return SimpleNamespace(root=root, ax=ax, capture=capture, failure=native_modules.protocol.Failure)


def text_field(name, parent, *, focused):
    field = Node(name, parent, role="text", interfaces=("Text", "EditableText"))
    field.states.add("EDITABLE")
    if focused:
        field.states.add("FOCUSED")
    return field


def spreadsheet(window, *, focused):
    pane = Node("pane", window.root, role="root pane")
    document = Node("document", pane, role="document spreadsheet")
    sheet = Virtual("sheet", document, 1 << 30)
    toolbar = Node("toolbar", pane, role="tool bar")
    return sheet, text_field("name-box", toolbar, focused=focused)


def places_and_files(window, *, rows, focused_place=None, controls_before=0):
    header = Node("header", window.root, role="tool bar")
    for index in range(controls_before):
        Node(f"control-{index}", header, role="push button")
    sidebar = Node("sidebar", window.root, role="scroll pane")
    places = Node("places", sidebar, role="list box", states=("SHOWING", "VISIBLE", "MANAGES_DESCENDANTS"))
    for index in range(11):
        item = Node(f"place-{index}", places, role="list item")
        if index == focused_place:
            item.states.add("FOCUSED")
    files = Node("files", window.root, role="table", states=("SHOWING", "VISIBLE", "MANAGES_DESCENDANTS"))
    for index in range(rows * 4):
        Node(f"file-cell-{index}", files, role="table cell")
    return places, files


@pytest.mark.parametrize("reported", (True, False), ids=("field-reports-focus", "no-focus-reported"))
def test_field_after_a_huge_sheet_is_found_without_reading_its_cells(window, reported):
    # A spreadsheet's name field has keyboard focus. The sheet comes first in
    # document order and reports a billion cells; no search may read them.
    sheet, name_box = spreadsheet(window, focused=reported)

    sequence = window.capture()

    assert sheet.created == {"provider": 0, "client": 0}
    assert sequence.obj is (name_box if reported else None)
    sequence.validate()


def test_provider_resumes_after_a_huge_sheet_beyond_the_tree_budget(window):
    menu = Node("menu", window.root)
    for index in range(1100):
        Node(f"command-{index}", menu)
    sheet, field = spreadsheet(window, focused=True)

    sequence = window.capture()

    assert sequence.obj is field
    assert sequence.source == "collection"
    assert sheet.created == {"provider": 0, "client": 0}
    sequence.validate()


def test_file_list_focused_as_its_window_opens_is_the_receiver(window):
    # No focus event was seen yet. An unfocused managed list of places comes
    # before the focused file list of 300 rows, more than the tree walk reads.
    _, files = places_and_files(window, rows=300)
    files.states.add("FOCUSED")

    sequence = window.capture()

    assert sequence.obj is files
    sequence.validate()


@pytest.mark.parametrize("target", ("app", "list"))
def test_item_alone_focused_inside_a_small_managed_list_is_the_receiver(window, target):
    # The list of places does not report focus; one of its items does. More
    # controls come before it than the tree walk reads.
    places, _ = places_and_files(window, rows=10, focused_place=3, controls_before=1100)

    sequence = window.capture(places if target == "list" else None)

    assert sequence.obj is places.children[3]
    sequence.validate()


def test_field_after_a_managed_document_of_one_child_is_found(window):
    # A text document manages one page before a search field in its toolbar,
    # with more controls on the way than the tree walk reads.
    pane = Node("pane", window.root, role="root pane")
    document = Node("document", pane, role="document text", states=("SHOWING", "VISIBLE", "MANAGES_DESCENDANTS"))
    page = Node("page", document, role="page")
    for index in range(3):
        Node(f"paragraph-{index}", page, role="paragraph")
    menus = Node("menus", pane, role="menu bar")
    for index in range(1100):
        Node(f"command-{index}", menus, role="push button")
    find = text_field("find", Node("find-bar", pane, role="tool bar"), focused=True)

    sequence = window.capture()

    assert sequence.obj is find
    sequence.validate()


def test_tree_walk_takes_over_when_parents_do_not_lead_back_to_the_window(window):
    # The sheet's parent chain ends at another frame: the later siblings are
    # unknown to the provider search, and the bounded tree walk decides.
    sheet, name_box = spreadsheet(window, focused=True)
    other = Node("other-frame", role="frame")
    other.children.append(sheet)
    sheet.parent = other

    sequence = window.capture()

    assert sequence.obj is name_box
    assert sequence.source == "tree"
    assert sheet.created == {"provider": 0, "client": 0}
    sequence.validate()


@pytest.mark.parametrize("read", ("state", "live"))
@pytest.mark.parametrize("addressed", (False, True), ids=("app", "field"))
def test_temporary_provider_read_failure_uses_tree_fallback(window, read, addressed):
    # The first state read of the container fails once; the tree walk then finds the field.
    container = Node("managed", window.root, states=("SHOWING", "VISIBLE", "MANAGES_DESCENDANTS"))
    field = text_field("field", window.root, focused=True)
    owner, name = (window.ax, "live") if read == "live" else (window.ax.atspi.Accessible, "get_state_set")
    original, failed = getattr(owner, name), False

    def once(obj, *args):
        nonlocal failed
        if not failed and obj is container:
            failed = True
            if read == "state":
                return None
            raise window.failure("The native target could not be read.", "observation_incomplete")
        return original(obj, *args)

    with patch.object(owner, name, once):
        sequence = window.capture(field if addressed else None)

    assert failed
    assert sequence.obj is field
    assert sequence.source == "tree"
    sequence.validate()


@pytest.mark.parametrize("code", ("cancelled", "deadline_exceeded"))
def test_provider_request_failure_does_not_enter_tree_fallback(window, native_modules, code):
    container = Node("managed", window.root, states=("SHOWING", "VISIBLE", "MANAGES_DESCENDANTS"))
    text_field("field", window.root, focused=True)
    failure = window.failure("The request cannot continue.", code)
    discovery = native_modules.sequence.NativeFocusDiscovery(window.ax, window.root, window.ax.ctx)

    def live(obj):
        if obj is container:
            raise failure

    with patch.object(window.ax, "live", live), patch.object(discovery, "_walk") as walk:
        with pytest.raises(window.failure) as raised:
            discovery.discover()

    assert raised.value is failure
    walk.assert_not_called()


def searched_menu(parent):
    menu = Node(f"{parent.name}-menu", parent)
    for index in range(1100):
        Node(f"{parent.name}-command-{index}", menu)


def managed_then_siblings(parent, count):
    """A container that stops the provider's query, then siblings that each cost two steps."""
    Node(f"{parent.name}-managed", parent, states=("SHOWING", "VISIBLE", "MANAGES_DESCENDANTS"))
    return [Node(f"{parent.name}-sibling-{index}", parent) for index in range(count)]


def capture_past_the_step_budget(window, target=None):
    """Capture, and check that the provider's steps ended before the last sibling."""
    with patch.object(window.ax.atspi.Collection, "get_matches", wraps=provider_matches) as queries:
        sequence = window.capture(target)
    scopes = [call.args[0].name for call in queries.call_args_list]
    assert len(scopes) < 256 and not any(name.endswith("-sibling-127") for name in scopes)
    return sequence


@pytest.mark.parametrize("addressed", (False, True), ids=("app", "field"))
@pytest.mark.parametrize("menu", ("before", "after"))
def test_step_budget_keeps_the_receiver_beyond_what_the_provider_searched(window, addressed, menu):
    # The provider's steps end among the siblings of the container. It had
    # already searched more controls than the tree walk reads: before the
    # container with its first query, or after it with a later one.
    if menu == "before":
        searched_menu(window.root)
    Node("managed", window.root, states=("SHOWING", "VISIBLE", "MANAGES_DESCENDANTS"))
    if menu == "after":
        searched_menu(window.root)
    for index in range(128):
        Node(f"root-sibling-{index}", window.root)
    field = text_field("field", window.root, focused=True)

    sequence = capture_past_the_step_budget(window, field if addressed else None)

    assert sequence.obj is field
    assert sequence.source == "collection"
    sequence.validate()


@pytest.mark.parametrize("focused", range(120, 132))
def test_receiver_at_the_position_where_the_steps_end_is_found(window, focused):
    # The steps end before the sibling at index 127. A receiver just before
    # that position is the provider's; from it on, the client's.
    searched_menu(window.root)
    siblings = managed_then_siblings(window.root, 140)
    siblings[focused].states.add("FOCUSED")

    sequence = window.capture()

    assert sequence.obj is siblings[focused]
    assert sequence.source == "collection"


@pytest.mark.parametrize("receiver", ("inside", "after"))
def test_step_budget_ending_in_a_nested_scope_reads_on_in_document_order(window, receiver):
    # The steps end among the siblings inside a panel, and both levels start
    # with controls the provider had searched. Reading on takes the rest of
    # the panel first, then what follows the panel up to the window.
    searched_menu(window.root)
    panel = Node("panel", window.root)
    searched_menu(panel)
    inside = managed_then_siblings(panel, 140)[-1]
    after = text_field("field", window.root, focused=True)
    if receiver == "inside":
        inside.states.add("FOCUSED")

    sequence = capture_past_the_step_budget(window)

    assert sequence.obj is (inside if receiver == "inside" else after)
    assert sequence.source == "collection"
    sequence.validate()


def test_step_budget_ending_in_a_hidden_scope_reads_on_after_it(window):
    # The steps end inside a closed panel that kept a focused control. Reading
    # on leaves the panel, as the tree walk does, and reaches the field.
    panel = Node("closed", window.root, states=())
    managed_then_siblings(panel, 128)
    text_field("retained", panel, focused=True)
    field = text_field("field", window.root, focused=True)

    sequence = capture_past_the_step_budget(window)

    assert sequence.obj is field
    assert sequence.source == "collection"
    sequence.validate()


def test_focused_table_past_the_step_budget_is_the_receiver(window):
    # The focused file list holds more cells than the tree walk reads. Past
    # the budget it is still the first FOCUSED object, as the provider answers,
    # and its cells are not read.
    managed_then_siblings(window.root, 128)
    files = Node("files", window.root, role="table", states=("SHOWING", "VISIBLE", "MANAGES_DESCENDANTS", "FOCUSED"))
    for index in range(1200):
        Node(f"file-cell-{index}", files, role="table cell")

    sequence = capture_past_the_step_budget(window)

    assert sequence.obj is files
    assert sequence.source == "collection"
    sequence.validate()


def test_step_budget_at_an_unknown_position_skips_the_searched_scopes(window):
    # The steps end inside a panel whose place in the window cannot be read:
    # its parent is another frame. The tree walk decides, and does not spend
    # its nodes on the menu that a provider query had searched completely.
    # Unchanged by reading on.
    Node("managed", window.root, states=("SHOWING", "VISIBLE", "MANAGES_DESCENDANTS"))
    searched_menu(window.root)
    panel = Node("panel", window.root)
    managed_then_siblings(panel, 128)
    field = text_field("field", window.root, focused=True)
    panel.parent = Node("other-frame", role="frame")
    panel.parent.children.append(panel)

    sequence = capture_past_the_step_budget(window)

    assert sequence.obj is field
    assert sequence.source == "tree"
    sequence.validate()


@pytest.mark.parametrize("reported", (-1, 0, 3), ids=("no-index", "index-too-small", "index-too-large"))
@pytest.mark.parametrize("ends", ("search-completes", "steps-end"))
def test_control_that_misreports_its_index_is_looked_up_in_its_parent(window, reported, ends):
    # GTK 3 gives the content box of a dialog with a header bar the index of
    # the header bar. The panel here reports no index, the index of the menu
    # before it, or the index of the field after it. The search resumes after
    # the place the window really holds the panel at: the menu is not searched
    # again and the field is not passed over, also when reading on.
    searched_menu(window.root)
    panel = Node("panel", window.root)
    managed_then_siblings(panel, 128 if ends == "steps-end" else 3)
    Node("status", window.root)
    field = text_field("field", window.root, focused=True)
    original = window.ax.atspi.Accessible.get_index_in_parent

    def index(obj):
        return reported if obj is panel else original(obj)

    with patch.object(window.ax.atspi.Accessible, "get_index_in_parent", index):
        with patch.object(window.ax.atspi.Collection, "get_matches", wraps=provider_matches) as queries:
            sequence = window.capture()

    scopes = [call.args[0].name for call in queries.call_args_list]
    assert scopes.count("root-menu") == 0 and scopes.count("panel") == 0
    assert ("status" in scopes) == (ends == "search-completes")
    assert sequence.obj is field
    assert sequence.source == "collection"
    sequence.validate()


@pytest.mark.parametrize("addressed", (False, True), ids=("app", "field"))
def test_reading_on_leaves_the_tree_walk_its_nodes(window, addressed):
    # While the provider's steps run, the focused field and the searched menu
    # change places. The field is now before the position where the steps
    # end, and more controls than a walk reads come after that position.
    # Reading on finds no focus within its own nodes, and the tree walk still
    # has all of its own for the window, where the field is its second node.
    searched_menu(window.root)
    siblings = managed_then_siblings(window.root, 140)
    field = text_field("field", window.root, focused=True)
    moved = []

    def matches(scope, *rest):
        answer = provider_matches(scope, *rest)
        if scope is siblings[100] and not moved:
            children = window.root.children
            children[0], children[-1] = children[-1], children[0]
            moved.append(True)
        return answer

    with patch.object(window.ax.atspi.Collection, "get_matches", matches):
        sequence = window.capture(field if addressed else None)

    assert moved
    assert sequence.obj is field
    assert sequence.source == "tree"
    sequence.validate()


def test_window_larger_than_the_node_budget_without_focus_is_still_reported(window, native_modules):
    # Unchanged: the allowance of a named control's walk is not the window's.
    for index in range(1100):
        Node(f"control-{index}", window.root)
    discovery = native_modules.sequence.NativeFocusDiscovery(window.ax, window.root, window.ax.ctx)

    with pytest.raises(window.failure, match="exceeded its initial budget"):
        discovery.discover()


def test_looping_provider_answers_exhaust_the_step_budget_and_the_client_reads_on(window):
    container = Node("managed", window.root, states=("SHOWING", "VISIBLE", "MANAGES_DESCENDANTS"))
    field = text_field("field", window.root, focused=True)
    calls = 0

    def matches(*_):
        nonlocal calls
        calls += 1
        assert calls <= 256
        return [container]

    with patch.object(window.ax.atspi.Collection, "get_matches", matches):
        sequence = window.capture()

    assert calls == 256
    assert sequence.obj is field
    assert sequence.source == "collection"
    sequence.validate()


def test_completed_provider_search_without_focus_still_walks_the_tree(window):
    sheet, _ = spreadsheet(window, focused=False)
    with patch.object(window.ax.atspi.Accessible, "get_child_at_index", wraps=child_at) as children:
        sequence = window.capture()

    assert any(call.args[0] is window.root for call in children.call_args_list)
    assert sequence.obj is None
    assert sequence.source == "x11"
    assert sheet.created == {"provider": 0, "client": 0}


@pytest.mark.parametrize("count", (None, 1, 65536), ids=("ordinary", "small", "at-limit"))
def test_bounded_scopes_keep_their_provider_queries_and_receiver(window, count):
    if count is None:
        field = text_field("field", Node("panel", window.root), focused=True)
        scopes = [window.root]
    else:
        container = Virtual("rows", window.root, count, focused_child=0)
        scopes = [window.root, container]

    with patch.object(window.ax.atspi.Collection, "get_matches", wraps=provider_matches) as queries:
        sequence = window.capture()

    rule = ({"FOCUSED", "MANAGES_DESCENDANTS"}, "any")
    assert [call.args for call in queries.call_args_list] == [(scope, rule, "canonical", 1, True) for scope in scopes]
    if count is None:
        assert sequence.obj is field
    else:
        assert sequence.obj.parent is container
        assert sequence.obj.index == 0
    assert sequence.source == "collection"
    sequence.validate()


def oversized_list(window, *, focused_child, controls=0):
    pane = Node("pane", window.root, role="root pane")
    toolbar = Node("toolbar", pane, role="tool bar")
    for index in range(controls):
        Node(f"control-{index}", toolbar, role="push button")
    huge = Virtual("rows", pane, 70_000, role="list", focused_child=focused_child)
    text_field("field", toolbar, focused=False)
    return pane, huge


def test_known_limit_focus_only_inside_an_oversized_managed_list(window):
    # Past 65,536 children no search of the window enters an unfocused managed
    # container, even when an item inside it is focused, and app typing names
    # no control. Check the child-read bound; this case makes no claim that
    # recipient discovery is complete.
    _, huge = oversized_list(window, focused_child=3)

    window.capture()

    assert huge.created == {"provider": 0, "client": 0}


@pytest.mark.parametrize(
    ("target", "controls"),
    (("list", 0), ("list", 1100), ("item", 0), ("item", 1100), ("pane", 0)),
    ids=("list", "list-in-a-window-past-the-node-budget", "item", "item-in-a-window-past-the-node-budget", "pane"),
)
def test_item_alone_focused_inside_an_addressed_oversized_list_is_the_receiver(window, target, controls):
    # Typing on an element names a control: the list, the item, or a pane
    # around the list. The provider finds no focus outside the list and is not
    # asked to search it; the walk of the named control reads the items in
    # order, before the tree walk spends its nodes on the window's controls.
    pane, huge = oversized_list(window, focused_child=3, controls=controls)
    item = huge.child(3, provider=False)
    huge.created["client"] = 0

    sequence = window.capture({"list": huge, "pane": pane, "item": item}[target])

    assert (sequence.obj.parent, sequence.obj.index) == (huge, 3)
    assert huge.created == {"provider": 0, "client": 0 if target == "item" else 4}
    sequence.validate()


def test_named_control_is_not_walked_when_the_search_met_no_oversized_container(window):
    # Nothing is focused and no container is oversized: the walk of the named
    # pane has nothing to add, and typing on it reads what app typing reads.
    pane, huge = oversized_list(window, focused_child=None, controls=50)
    huge.count = 100
    with patch.object(window.ax.atspi.Accessible, "get_child_at_index", wraps=child_at) as children:
        window.capture()
        app_reads = children.call_count
        with pytest.raises(window.failure, match="no observed current keyboard recipient"):
            window.capture(pane)

    assert children.call_count == 2 * app_reads


@pytest.mark.parametrize("target", ("list", "pane"))
def test_item_inside_an_oversized_list_is_the_receiver_after_a_pointer_focus(window, target):
    # After a pointer focus the search starts at the named control, not at
    # the window: the list is read as the start of that search, or as an
    # oversized container inside the named pane.
    pane, huge = oversized_list(window, focused_child=3)

    sequence = window.capture(huge if target == "list" else pane, pointer_focused=True)

    assert (sequence.obj.parent, sequence.obj.index) == (huge, 3)
    assert huge.created == {"provider": 0, "client": 4}
    sequence.validate()


def test_first_of_two_addressed_oversized_lists_is_read_first(window):
    pane = Node("pane", window.root, role="root pane")
    first = Virtual("first", pane, 70_000, role="list", focused_child=2)
    second = Virtual("second", pane, 70_000, role="list", focused_child=1)

    sequence = window.capture(pane)

    assert (sequence.obj.parent, sequence.obj.index) == (first, 2)
    assert second.created == {"provider": 0, "client": 0}


def test_container_forwarding_observes_the_item_inside_the_requested_oversized_list(window, native_modules):
    # Typing on a container first asks which control inside it holds focus.
    _, huge = oversized_list(window, focused_child=3)
    current = importlib.import_module("computer_use_linux.control.native_current_receiver")
    service = current.NativeCurrentReceiver(
        SimpleNamespace(ax=window.ax), SimpleNamespace(keep=lambda _surface, obj: obj.name), None
    )

    evidence = service._observe(huge, {"surface": "s"}, SimpleNamespace(accessible=window.root), window.ax.ctx)

    assert evidence == {"state": "confirmed", "node": "rows-cell-3", "ancestors": ["rows"]}
    assert huge.created == {"provider": 0, "client": 4}


def test_app_typing_under_a_focused_scope_reads_no_oversized_list(window):
    # Unchanged: narrowing to a focused pane is still a search of the window,
    # and app typing names no control.
    window.root.interfaces.remove("Collection")
    pane = Node("pane", window.root, states=("SHOWING", "VISIBLE", "FOCUSED"))
    huge = Virtual("rows", pane, 70_000, role="list", focused_child=3)

    sequence = window.capture()

    assert sequence.obj is pane
    assert huge.created == {"provider": 0, "client": 0}


@pytest.mark.parametrize(
    "search",
    (
        "no-provider-search",
        "container-at-a-misreported-index",
        "steps-ended-at-an-unknown-position",
        "steps-ended-at-a-misreported-index",
    ),
)
def test_window_search_precedes_the_walk_of_the_named_control(window, search):
    # The window has a focused field outside the named list, and the search
    # of the window is not complete before the tree walk: there is no provider
    # search, or a control reports an index that its parent does not confirm,
    # or the steps end where the position cannot be read. The tree walk comes
    # first, finds the field, and the items of the list are not read.
    pane = Node("pane", window.root)
    huge = Virtual("rows", pane, 70_000, role="list", focused_child=3)
    misplaced = None
    if search == "no-provider-search":
        window.root.interfaces.remove("Collection")
    elif search == "container-at-a-misreported-index":
        misplaced = pane
    else:
        panel = Node("panel", window.root)
        managed_then_siblings(panel, 128)
        if search == "steps-ended-at-an-unknown-position":
            panel.parent = Node("other-frame", role="frame")
            panel.parent.children.append(panel)
        else:
            misplaced = panel
    text_field("field", window.root, focused=True)
    original = window.ax.atspi.Accessible.get_index_in_parent
    # The misplaced control answers with the index of the field, the window's
    # last child, so that resuming after it would pass over the field.
    index_of_field = len(window.root.children) - 1

    def index(obj):
        return index_of_field if obj is misplaced else original(obj)

    with patch.object(window.ax.atspi.Accessible, "get_index_in_parent", index):
        with pytest.raises(window.failure, match="independent control"):
            window.capture(huge)

    assert huge.created == {"provider": 0, "client": 0}


def test_addressed_oversized_list_is_read_without_a_provider_search(window):
    # The window offers no Collection: the tree walk reads the window, passing
    # over the list, and the walk of the named list follows it.
    _, huge = oversized_list(window, focused_child=3)
    window.root.interfaces.remove("Collection")

    sequence = window.capture(huge)

    assert (sequence.obj.parent, sequence.obj.index) == (huge, 3)
    assert huge.created == {"provider": 0, "client": 4}
    sequence.validate()


@pytest.mark.parametrize("target", ("list", "pane"))
def test_addressed_oversized_list_passed_before_the_step_budget_ended_is_read(window, target):
    # The provider searched the pane and passed the list in it, then its steps
    # ended among the siblings. Reading on finds no focus after them, and the
    # named control is read, although the provider's search of it was complete.
    Node("managed", window.root, states=("SHOWING", "VISIBLE", "MANAGES_DESCENDANTS"))
    pane = Node("pane", window.root, role="root pane")
    huge = Virtual("rows", pane, 70_000, role="list", focused_child=3)
    for index in range(140):
        Node(f"root-sibling-{index}", window.root)

    sequence = capture_past_the_step_budget(window, huge if target == "list" else pane)

    assert (sequence.obj.parent, sequence.obj.index) == (huge, 3)
    assert huge.created == {"provider": 0, "client": 4}
    sequence.validate()


def test_search_inside_an_oversized_list_reads_its_items(window, native_modules):
    _, huge = oversized_list(window, focused_child=3)
    discovery = native_modules.sequence.NativeFocusDiscovery(window.ax, window.root, window.ax.ctx)

    found, path = discovery.discover(subtree=huge)

    assert (found.parent, found.index) == (huge, 3)
    assert path == ("rows-cell-3", "rows", "pane", "root")
    assert huge.created == {"provider": 0, "client": 4}


@pytest.mark.parametrize("ending", ("allowance", "failed-read"))
def test_reading_an_addressed_oversized_list_cannot_fail_a_known_receiver(window, ending):
    # A focus event named an item far inside the list. Reading the list ends
    # before that item, at its allowance or at an item that cannot be read.
    # Neither is a failure, and the known receiver is kept.
    _, huge = oversized_list(window, focused_child=5000)
    item = huge.child(5000, provider=False)
    huge.created["client"] = 0
    window.ax.focus_events[item.name] = item
    original = window.ax.atspi.Accessible.get_child_at_index

    def read(obj, index):
        return None if (ending, obj, index) == ("failed-read", huge, 2) else original(obj, index)

    with patch.object(window.ax.atspi.Accessible, "get_child_at_index", read):
        sequence = window.capture(huge)

    assert sequence.obj is item
    assert huge.created["provider"] == 0
    # The list itself is the first of the 1,024 objects its walk reads.
    assert huge.created["client"] == (2 if ending == "failed-read" else 1023)
    sequence.validate()


@pytest.mark.parametrize("code", ("cancelled", "deadline_exceeded"))
def test_request_failure_while_reading_an_addressed_oversized_list_is_raised(window, native_modules, code):
    _, huge = oversized_list(window, focused_child=5000)
    failure = window.failure("The request cannot continue.", code)
    discovery = native_modules.sequence.NativeFocusDiscovery(window.ax, window.root, window.ax.ctx)
    original = window.ax.atspi.Accessible.get_child_at_index

    def read(obj, index):
        if obj is huge and index == 2:
            raise failure
        return original(obj, index)

    with patch.object(window.ax.atspi.Accessible, "get_child_at_index", read):
        with pytest.raises(window.failure) as raised:
            discovery.discover(addressed=huge)

    assert raised.value is failure


@pytest.mark.parametrize("items", ("distinct", "one-object"))
def test_known_limit_focus_far_inside_an_addressed_oversized_list(window, items):
    # No event named the item, and it lies past what the walk of the named
    # list reads, also when the list answers every index with one object.
    # Check the read bounds; this case makes no claim that recipient discovery
    # is complete.
    _, huge = oversized_list(window, focused_child=5000)
    shared = Node("rows-cell", role="table cell", states=("VISIBLE",))
    shared.parent, shared.index = huge, 0
    original, reads = window.ax.atspi.Accessible.get_child_at_index, []

    def read(obj, index):
        if obj is not huge:
            return original(obj, index)
        reads.append(index)
        return shared if items == "one-object" else original(obj, index)

    with patch.object(window.ax.atspi.Accessible, "get_child_at_index", read):
        with pytest.raises(window.failure):
            window.capture(huge)

    assert huge.created["provider"] == 0
    # The list itself is the first of the 1,024 objects its walk reads.
    assert reads == list(range(1023))
