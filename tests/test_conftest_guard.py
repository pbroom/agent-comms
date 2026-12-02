"""(C3-2b-5; the independent review of #147, R2) The conftest's supervisor guard (`_no_supervisor_left`) restores
`ShimChild.__init__` in order with a test's own patch of it, through the shared `monkeypatch`: after a test that
patches `__init__`, the class's `__init__` is the original, never the guard's wrapper (a growing chain of wrappers
keeping handles alive). The guard's fixture function is driven here as pytest drives it: the shared `monkeypatch`
set up first and undone last."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import conftest
from agent_comms import shimchild


def _guard():
    fn = conftest._no_supervisor_left
    return getattr(fn, "__wrapped__", None) or getattr(fn, "_fixture_function", None) or fn.__pytest_wrapped__.obj


def test_r2_after_a_test_that_patches_shimchild_init_the_class_has_its_original_back():
    outer = shimchild.ShimChild.__init__    # (this very test's guard's recorder: put back at the end)
    original = conftest._SHIM_INIT[0]
    shimchild.ShimChild.__init__ = original
    try:
        shared = pytest.MonkeyPatch()       # (the test's `monkeypatch`, set up before the guard, undone after it)
        guard = _guard()(SimpleNamespace(node=SimpleNamespace(nodeid="the test")), shared)
        next(guard)                         # (the guard's setup: its recorder installed)
        assert shimchild.ShimChild.__init__ is not original, "the guard records"
        shared.setattr(shimchild.ShimChild, "__init__", lambda self, *a, **k: None)     # (the test's own patch)
        with pytest.raises(StopIteration):
            next(guard)                     # (the guard's teardown: nothing was started)
        shared.undo()                       # (the shared monkeypatch's teardown, after the guard's)
        assert shimchild.ShimChild.__init__ is original, "the original, never the guard's wrapper"
    finally:
        shimchild.ShimChild.__init__ = outer


def test_r2_every_test_starts_with_the_original_init():
    """The guard's setup checks it for every test (a leak errors the next one): here, as any test sees it."""
    assert conftest._SHIM_INIT and shimchild.ShimChild.__init__ is not conftest._SHIM_INIT[0], \
        "inside a test the guard's recorder is installed over the original it checked"
