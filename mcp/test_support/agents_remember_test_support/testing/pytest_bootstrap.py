"""Reusable pytest bootstrap with no certifying or external-service capability."""

from __future__ import annotations

import asyncio
import os
from asyncio import events
from collections.abc import Iterator
from typing import TYPE_CHECKING
from unittest import mock

import pytest

from agents_remember_test_support.testing.event_loop import new_test_event_loop
from agents_remember_test_support.testing.global_state import (
    begin_pytest_process,
    end_pytest_process,
    reset_process_mutable_state,
    restore_owned_mutable_state,
    snapshot_owned_mutable_state,
)
from agents_remember_test_support.testing.random_order import shuffle_items

if TYPE_CHECKING:
    from agents_remember.models.host.port import HostPort

begin_pytest_process()


def pytest_configure(config: pytest.Config) -> None:
    # Runner uses events.new_event_loop. Tests can also use asyncio's public alias.
    for module in (events, asyncio):
        factory = mock.patch.object(module, "new_event_loop", new_test_event_loop)
        factory.start()
        config.add_cleanup(factory.stop)
    # A test module may build the command line while it is collected, and the command line asks
    # the bound host for its commands, so the host is bound before collection as well.
    _bind_test_host()


def pytest_unconfigure(config: pytest.Config) -> None:
    del config
    end_pytest_process()


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--random-order-seed",
        type=int,
        default=None,
        help="shuffle collected tests with this deterministic seed and report it in the header",
    )


def pytest_report_header(config: pytest.Config) -> str | None:
    seed = config.getoption("random_order_seed")
    return f"random-order seed: {seed}" if seed is not None else None


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    seed = config.getoption("random_order_seed")
    if seed is not None:
        shuffle_items(items, seed)


@pytest.fixture(scope="session", autouse=True)
def _isolate_pytest_process_cache(
    tmp_path_factory: pytest.TempPathFactory,
    worker_id: str,
) -> Iterator[None]:
    del worker_id
    with mock.patch.dict(
        os.environ,
        {"XDG_CACHE_HOME": str(tmp_path_factory.getbasetemp() / "xdg-cache")},
    ):
        yield


@pytest.fixture(autouse=True)
def reject_owned_global_state_leaks() -> Iterator[None]:
    previous = snapshot_owned_mutable_state()
    yield
    changed = restore_owned_mutable_state(previous)
    if changed:
        pytest.fail(
            "test leaked owned module-level mutable state; restore it inside the test:\n"
            + "\n".join(changed),
            pytrace=False,
        )


def _paseo_host() -> HostPort:
    from agents_remember.cli.paseo_host import PaseoHost  # noqa: PLC0415

    return PaseoHost()


def _bind_test_host() -> None:
    """Bind the agent host the way the product's composition roots do: the port, on the adapter.

    The adapter looks its native bindings up at call time, so a test's replacement of one still
    applies.
    """

    from agents_remember.models.host.port import bind_host_port  # noqa: PLC0415

    bind_host_port(_paseo_host)


@pytest.fixture(scope="module", autouse=True)
def reset_process_state_at_module_boundaries() -> Iterator[None]:
    def reset() -> None:
        reset_process_mutable_state()
        # The worktree services' holder (kernel.worktree_service_binding) is one object, not a
        # module-level collection the state scanner can see. The base's register row for the
        # module it replaced cleared the binding here; a server built by one module must not
        # answer the next module's operation through its supplier (MIK-R204 rule 3).
        from agents_remember.kernel.worktree_service_binding import (  # noqa: PLC0415
            reset_worktree_services,
        )

        reset_worktree_services()
        _bind_test_host()

    reset()
    try:
        yield
    finally:
        reset()
