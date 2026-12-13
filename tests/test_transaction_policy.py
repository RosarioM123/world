"""RBAC policy gate on transaction transitions.

Without a registry, behavior is unchanged (actor strings are
self-asserted, as documented). With a registry, each transition
requires the matching permission, so a viewer cannot propose and
a contributor cannot approve their own work into execution.
"""

import pytest

from world import World
from world.actors import Actor, ActorRegistry, PermissionDenied, Role
from world.transactions import authorize, begin_execution, propose


@pytest.fixture()
def world(tmp_path):
    return World("policy", dir=tmp_path)


@pytest.fixture()
def registry():
    reg = ActorRegistry()
    reg.register(Actor("alice", roles={Role.CONTRIBUTOR}))
    reg.register(Actor("bob", roles={Role.APPROVER}))
    reg.register(Actor("carol", roles={Role.EXECUTOR}))
    reg.register(Actor("eve", roles={Role.VIEWER}))
    return reg


def test_viewer_cannot_propose_with_registry(world, registry):
    with pytest.raises(PermissionDenied):
        propose(world, "tx1", "pay", {}, actor="eve", registry=registry)


def test_unregistered_actor_cannot_propose_with_registry(world, registry):
    with pytest.raises(PermissionDenied):
        propose(world, "tx1", "pay", {}, actor="mallory", registry=registry)


def test_contributor_proposes_approver_authorizes_executor_runs(world, registry):
    propose(
        world,
        "tx1",
        "pay",
        {"requires_approval": True},
        actor="alice",
        registry=registry,
    )
    authorize(world, "tx1", actor="bob", approver="bob", registry=registry)
    key = begin_execution(world, "tx1", actor="carol", registry=registry)
    assert key == f"txkey-{world.world_id}-tx1"


def test_contributor_cannot_authorize(world, registry):
    propose(world, "tx1", "pay", {}, actor="alice", registry=registry)
    with pytest.raises(PermissionDenied):
        authorize(world, "tx1", actor="alice", registry=registry)


def test_approver_cannot_begin_execution(world, registry):
    propose(world, "tx1", "pay", {}, actor="alice", registry=registry)
    authorize(world, "tx1", actor="bob", registry=registry)
    with pytest.raises(PermissionDenied):
        begin_execution(world, "tx1", actor="bob", registry=registry)


def test_without_registry_behavior_is_unchanged(world):
    propose(world, "tx1", "pay", {}, actor="anyone")
    authorize(world, "tx1", actor="anyone")
    assert begin_execution(world, "tx1", actor="anyone") == (
        f"txkey-{world.world_id}-tx1"
    )


def test_denied_transition_writes_nothing(world, registry):
    propose(world, "tx1", "pay", {}, actor="alice", registry=registry)
    before = world.version
    with pytest.raises(PermissionDenied):
        authorize(world, "tx1", actor="eve", registry=registry)
    assert world.version == before
