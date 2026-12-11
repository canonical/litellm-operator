# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.
"""State-transition tests for the LiteLLM charm."""

import dataclasses
import os

import pytest
from ops import ActiveStatus, BlockedStatus, MaintenanceStatus, WaitingStatus, pebble, testing

import charm as charm_module
import workload
from charm import LiteLLMCharm
from defaults import (
    ALIVE_CHECK,
    CONFIG_PATH,
    CONTAINER,
    DRAIN_CHECK,
    DRAIN_FILE,
    PORT,
    READY_CHECK,
    SERVICE,
)

MODELS = "[{name: local, model: openai/qwen, api-base: 'http://10.0.0.1:8888/v1'}]"
SECRET_CONTENT = {"master-key": "sk-master", "openai": "sk-upstream"}


@pytest.fixture(autouse=True)
def workload_ready(monkeypatch):
    """Stub the direct readiness probe. Tests flip it through the returned dict."""
    state = {"ready": True}
    monkeypatch.setattr(charm_module, "_ready", lambda: state["ready"])
    monkeypatch.setattr(charm_module, "_wait_ready", lambda timeout: None)
    monkeypatch.setattr(charm_module, "_wait_for_probe", lambda: None)
    return state


@pytest.fixture
def ctx():
    return testing.Context(LiteLLMCharm)


def _secret(content=None):
    return testing.Secret(tracked_content=content or SECRET_CONTENT)


def _container(**kwargs):
    kwargs.setdefault("can_connect", True)
    return testing.Container(CONTAINER, **kwargs)


def _running(check_status=pebble.CheckStatus.UP):
    layer = workload.build_layer({}, "digest")
    return _container(
        layers={CONTAINER: pebble.Layer(layer)},
        service_statuses={SERVICE: pebble.ServiceStatus.ACTIVE},
        check_infos={
            testing.CheckInfo(
                READY_CHECK, level=pebble.CheckLevel.READY, status=check_status, threshold=2
            ),
            testing.CheckInfo(DRAIN_CHECK, level=pebble.CheckLevel.READY, threshold=1),
            testing.CheckInfo(ALIVE_CHECK, level=pebble.CheckLevel.ALIVE, threshold=6),
        },
    )


def _state(container, config=None, secret=None, **kwargs):
    secret = secret or _secret()
    options = {"credentials-secret": secret.id, "models": MODELS}
    options.update(config or {})
    return testing.State(
        containers={container}, config=options, secrets={secret}, leader=True, **kwargs
    )


def test_waits_without_models(ctx):
    """FR-007: no models, no service."""
    out = ctx.run(ctx.on.config_changed(), _state(_container(), config={"models": ""}))
    assert out.unit_status == WaitingStatus("waiting for model configuration")
    assert SERVICE not in out.get_container(CONTAINER).plan.services


def test_blocks_without_the_secret_option(ctx):
    state = _state(_container())
    state = testing.State(
        containers=state.containers, config={"models": MODELS}, secrets=state.secrets
    )
    out = ctx.run(ctx.on.config_changed(), state)
    assert isinstance(out.unit_status, BlockedStatus)
    assert "credentials-secret" in out.unit_status.message


def test_blocks_when_the_secret_cannot_be_read(ctx):
    """A secret that is not granted blocks with a message naming it."""
    container = _container()
    out = ctx.run(
        ctx.on.config_changed(),
        testing.State(
            containers={container},
            config={"credentials-secret": "secret:cvn0000000000000000g", "models": MODELS},
        ),
    )
    assert out.unit_status == BlockedStatus(
        "cannot read credentials-secret: run `juju grant-secret <secret> litellm`"
    )


def test_blocks_on_a_missing_credential(ctx):
    """FR-009: an entry naming a key the secret lacks blocks the unit."""
    models = "[{name: m, model: openai/x, credential: missing}]"
    out = ctx.run(ctx.on.config_changed(), _state(_container(), config={"models": models}))
    assert out.unit_status == BlockedStatus("model 'm': credentials-secret has no key 'missing'")


def test_plans_the_workload(ctx):
    """FR-001, FR-004, FR-005: the service runs with credentials in its environment."""
    out = ctx.run(ctx.on.pebble_ready(_container()), _state(_container()))
    container = out.get_container(CONTAINER)
    service = container.plan.services[SERVICE]
    assert "--config /etc/litellm/config.yaml --port 4000 --num_workers 1" in service.command
    # LiteLLM outlives a stopped pod briefly, so kube-proxy stops routing first.
    assert service.command.startswith(workload.STOP_WRAPPER)
    assert service.kill_delay == "15s"
    assert service.environment["LITELLM_MASTER_KEY"] == "sk-master"
    assert service.environment["LITELLM_CREDENTIAL_OPENAI"] == "sk-upstream"
    pushed = container.get_filesystem(ctx) / CONFIG_PATH.lstrip("/")
    text = pushed.read_text()
    assert "sk-master" not in text and "sk-upstream" not in text
    assert out.opened_ports == {testing.TCPPort(PORT)}


def test_config_change_restarts_the_service(ctx):
    """FR-008: a changed model changes the service environment.

    Pebble restarts a service whose plan changed on replan, so this is what
    makes the change apply. The restart itself is Pebble's behavior."""
    first = ctx.run(ctx.on.pebble_ready(_container()), _state(_container()))
    digest = first.get_container(CONTAINER).plan.services[SERVICE].environment
    container = first.get_container(CONTAINER)
    changed = _state(container, config={"models": "[{name: other, model: openai/y}]"})
    out = ctx.run(ctx.on.config_changed(), changed)
    after = out.get_container(CONTAINER).plan.services[SERVICE].environment
    assert after["LITELLM_CHARM_CONFIG_DIGEST"] != digest["LITELLM_CHARM_CONFIG_DIGEST"]


def test_secret_rotation_is_applied(ctx):
    """FR-008: a new secret revision reaches the workload."""
    secret = testing.Secret(
        tracked_content=SECRET_CONTENT,
        latest_content={**SECRET_CONTENT, "master-key": "sk-rotated"},
    )
    out = ctx.run(ctx.on.secret_changed(secret), _state(_container(), secret=secret))
    service = out.get_container(CONTAINER).plan.services[SERVICE]
    assert service.environment["LITELLM_MASTER_KEY"] == "sk-rotated"


def test_invalid_configuration_stops_the_service(ctx):
    out = ctx.run(ctx.on.config_changed(), _state(_running(), config={"models": "[: bad"}))
    assert out.unit_status == BlockedStatus("models is not valid YAML")
    assert out.get_container(CONTAINER).service_statuses[SERVICE] == pebble.ServiceStatus.INACTIVE


def test_active_when_ready(ctx):
    """FR-010: a ready workload is active."""
    out = ctx.run(ctx.on.update_status(), _state(_running()))
    assert out.unit_status == ActiveStatus()


def test_waiting_when_not_ready(ctx, workload_ready):
    """FR-010: a failing readiness check is reported."""
    workload_ready["ready"] = False
    out = ctx.run(ctx.on.update_status(), _state(_running()))
    assert out.unit_status == WaitingStatus("waiting for LiteLLM to become ready")


def test_price_map_fallback_is_reported(ctx, monkeypatch):
    """FR-031: a fallback to the bundled price map shows in status."""
    monkeypatch.setattr(
        LiteLLMCharm,
        "_check_cost_map",
        lambda self, key: setattr(self._stored, "cost_map_fallback", "too small"),
    )
    out = ctx.run(ctx.on.update_status(), _state(_running()))
    assert out.unit_status == ActiveStatus("model-cost-map-url not used, bundled price map in use")


def test_no_secret_in_status(ctx):
    """FR-005: status never shows a secret value."""
    models = "[{name: m, model: openai/x, credential: missing}]"
    out = ctx.run(ctx.on.config_changed(), _state(_container(), config={"models": models}))
    for value in SECRET_CONTENT.values():
        assert value not in out.unit_status.message


def test_proxy_change_on_update_status(ctx, monkeypatch):
    """FR-012: Juju fires no hook when the proxy changes, so update-status checks."""
    monkeypatch.setenv("JUJU_CHARM_HTTPS_PROXY", "http://squid:3128")
    out = ctx.run(ctx.on.update_status(), _state(_running()))
    service = out.get_container(CONTAINER).plan.services[SERVICE]
    assert service.environment["HTTPS_PROXY"] == "http://squid:3128"


class _Response:
    def __init__(self, body: bytes):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, *args):
        return self.body


def test_price_map_check_reads_the_fallback_reason(ctx, monkeypatch):
    """FR-031: the fallback reason LiteLLM reports is what status shows."""
    seen = {}

    def urlopen(request, timeout):
        seen["auth"] = request.headers.get("Authorization")
        return _Response(b'{"source": "local", "fallback_reason": "too small"}')

    monkeypatch.setattr(charm_module.urllib.request, "urlopen", urlopen)
    out = ctx.run(ctx.on.update_status(), _state(_running()))
    assert out.unit_status == ActiveStatus("model-cost-map-url not used, bundled price map in use")
    assert seen["auth"] == "Bearer sk-master"


def test_new_configuration_rechecks_the_price_map(ctx, monkeypatch):
    """FR-031: a fallback from the previous configuration does not outlive it."""
    monkeypatch.setattr(
        charm_module.urllib.request,
        "urlopen",
        lambda request, timeout: _Response(b'{"source": "remote", "fallback_reason": null}'),
    )
    stale = testing.StoredState(owner_path="LiteLLMCharm", content={"cost_map_fallback": "x"})
    out = ctx.run(ctx.on.config_changed(), _state(_running(), stored_states={stale}))
    assert out.unit_status == ActiveStatus()


def test_ingress_strips_the_path_prefix(ctx):
    """FR-011: Traefik strips /<model>-<app> before requests reach LiteLLM."""
    relation = testing.Relation("ingress", remote_app_name="traefik")
    out = ctx.run(ctx.on.relation_changed(relation), _state(_running(), relations={relation}))
    data = out.get_relation(relation.id).local_app_data
    assert data["strip-prefix"] == "true"
    assert data["port"] == str(PORT)


def test_named_options_reach_the_file(ctx):
    """FR-024: named options are rendered into the pushed configuration."""
    out = ctx.run(
        ctx.on.config_changed(),
        _state(_container(), config={"routing-strategy": "least-busy", "num-retries": 3}),
    )
    container = out.get_container(CONTAINER)
    text = (container.get_filesystem(ctx) / CONFIG_PATH.lstrip("/")).read_text()
    assert "routing_strategy: least-busy" in text
    assert "num_retries: 3" in text


def test_charm_owned_passthrough_blocks(ctx):
    """FR-022: a charm-owned key in the passthrough blocks, naming it."""
    out = ctx.run(
        ctx.on.config_changed(),
        _state(_container(), config={"extra-env": "DATABASE_URL=postgres://x"}),
    )
    assert out.unit_status == BlockedStatus(
        "extra-env must not set DATABASE_URL, the charm manages it"
    )


def test_conflicts_are_logged(ctx, caplog):
    """A passthrough setting that a named option overrides is logged."""
    ctx.run(
        ctx.on.config_changed(),
        _state(_container(), config={"router-settings": "{routing_strategy: least-busy}"}),
    )
    assert caplog.text.count("overrides router_settings.routing_strategy") == 1


def test_conflicts_are_not_logged_again_while_unchanged(ctx, caplog):
    """The conflict is logged when the configuration is applied, not on every hook."""
    config = {"router-settings": "{routing_strategy: least-busy}"}
    first = ctx.run(ctx.on.config_changed(), _state(_container(), config=config))
    container = dataclasses.replace(
        first.get_container(CONTAINER), service_statuses={SERVICE: pebble.ServiceStatus.ACTIVE}
    )
    caplog.clear()
    ctx.run(ctx.on.update_status(), _state(container, config=config))
    assert "overrides" not in caplog.text


DB_DATA = {
    "username": "relation-7",
    "password": "p@ss/word",
    "endpoints": "postgresql-k8s-primary.m.svc.cluster.local:5432",
    "database": "litellm",
}
DB_SECRET = {**SECRET_CONTENT, "encryption-key": "salt-1"}


def _database(data=None):
    return testing.Relation("database", remote_app_data=data if data is not None else DB_DATA)


def _peers(data=None):
    return testing.PeerRelation("litellm-peers", local_app_data=data or {})


def test_database_url_reaches_the_workload(ctx):
    """FR-016, FR-021: the relation's URL and the encryption key are passed on."""
    secret = _secret(DB_SECRET)
    out = ctx.run(
        ctx.on.config_changed(),
        _state(_container(), secret=secret, relations={_database(), _peers()}),
    )
    env = out.get_container(CONTAINER).plan.services[SERVICE].environment
    assert env["DATABASE_URL"] == (
        "postgresql://relation-7:p%40ss%2Fword@"
        "postgresql-k8s-primary.m.svc.cluster.local:5432/litellm"
    )
    assert env["LITELLM_SALT_KEY"] == "salt-1"
    assert env["STORE_MODEL_IN_DB"] == "False"
    peers = next(r for r in out.relations if r.endpoint == "litellm-peers")
    assert peers.local_app_data["database-used"] == "true"
    assert peers.local_app_data["encryption-key-digest"]


def test_master_key_only_without_database(ctx):
    """FR-017: no relation, no database settings."""
    out = ctx.run(ctx.on.config_changed(), _state(_container(), relations={_peers()}))
    env = out.get_container(CONTAINER).plan.services[SERVICE].environment
    assert "DATABASE_URL" not in env and "LITELLM_SALT_KEY" not in env


def test_keeps_serving_while_the_database_has_no_credentials(ctx):
    """FR-017: relating a database that is not ready yet does not stop the proxy."""
    out = ctx.run(
        ctx.on.update_status(),
        _state(_running(), secret=_secret(DB_SECRET), relations={_database({}), _peers()}),
    )
    assert out.unit_status == WaitingStatus("waiting for the database relation")
    container = out.get_container(CONTAINER)
    assert container.service_statuses[SERVICE] == pebble.ServiceStatus.ACTIVE
    assert "DATABASE_URL" not in container.plan.services[SERVICE].environment


def test_waits_for_credentials_of_a_database_in_use(ctx):
    """FR-018: once the database holds data, the unit does not serve without it."""
    out = ctx.run(
        ctx.on.config_changed(),
        _state(
            _running(),
            secret=_secret(DB_SECRET),
            relations={_database({}), _peers({"database-used": "true"})},
        ),
    )
    assert out.unit_status == WaitingStatus("waiting for the database relation")
    assert out.get_container(CONTAINER).service_statuses[SERVICE] == pebble.ServiceStatus.INACTIVE


def test_database_use_is_recorded_only_once_ready(ctx, workload_ready):
    """A database LiteLLM never became ready with is not recorded as in use."""
    workload_ready["ready"] = False
    out = ctx.run(
        ctx.on.config_changed(),
        _state(_container(), secret=_secret(DB_SECRET), relations={_database(), _peers()}),
    )
    peers = next(r for r in out.relations if r.endpoint == "litellm-peers")
    assert "database-used" not in peers.local_app_data


def test_database_needs_an_encryption_key(ctx):
    out = ctx.run(ctx.on.config_changed(), _state(_container(), relations={_database(), _peers()}))
    assert out.unit_status == BlockedStatus(
        "credentials-secret needs encryption-key with a database"
    )


def test_blocks_after_losing_the_database(ctx):
    """FR-018: a deployment that used the database never drops it silently."""
    out = ctx.run(
        ctx.on.config_changed(),
        _state(_running(), relations={_peers({"database-used": "true"})}),
    )
    assert out.unit_status == BlockedStatus(
        "database relation removed: relate postgresql again, or run continue-without-database"
    )
    assert out.get_container(CONTAINER).service_statuses[SERVICE] == pebble.ServiceStatus.INACTIVE


def test_relation_broken_blocks(ctx):
    """FR-018: the broken hook already treats the relation as gone."""
    database = _database()
    state = _state(
        _running(),
        secret=_secret(DB_SECRET),
        relations={database, _peers({"database-used": "true"})},
    )
    out = ctx.run(ctx.on.relation_broken(database), state)
    assert out.unit_status == BlockedStatus(
        "database relation removed: relate postgresql again, or run continue-without-database"
    )
    assert out.get_container(CONTAINER).service_statuses[SERVICE] == pebble.ServiceStatus.INACTIVE


def test_continue_without_database(ctx):
    """FR-018: the action clears the flags so the unit serves with the master key."""
    peers = _peers({"database-used": "true", "encryption-key-digest": "abc"})
    out = ctx.run(
        ctx.on.action("continue-without-database"), _state(_container(), relations={peers})
    )
    assert ctx.action_results == {"result": "serving with the master key only"}
    peers_out = next(r for r in out.relations if r.endpoint == "litellm-peers")
    assert "database-used" not in peers_out.local_app_data
    assert SERVICE in out.get_container(CONTAINER).plan.services


def test_continue_without_database_refused_while_related(ctx):
    with pytest.raises(testing.ActionFailed, match="still exists"):
        ctx.run(
            ctx.on.action("continue-without-database"),
            _state(
                _container(),
                secret=_secret(DB_SECRET),
                relations={_database(), _peers({"database-used": "true"})},
            ),
        )


def test_changed_encryption_key_blocks(ctx):
    """FR-021: a different key than the one the database was written with blocks."""
    from litellm_config import key_digest

    peers = _peers({"database-used": "true", "encryption-key-digest": key_digest("salt-0")})
    out = ctx.run(
        ctx.on.config_changed(),
        _state(_running(), secret=_secret(DB_SECRET), relations={_database(), peers}),
    )
    assert out.unit_status == BlockedStatus(
        "encryption-key changed: restore the key the database uses"
    )


@pytest.fixture
def store(monkeypatch):
    """Stand in for the valkey relation's data."""
    from litellm_config import StoreSettings

    settings = StoreSettings(host="valkey-primary", port=6379, username="u", password="pw")
    monkeypatch.setattr(LiteLLMCharm, "_store_settings", lambda self: settings)
    return settings


def test_several_units_need_the_store(ctx):
    """FR-028: more than one unit without a store blocks and serves nothing."""
    out = ctx.run(ctx.on.config_changed(), _state(_running(), planned_units=3))
    assert out.unit_status == BlockedStatus(
        "more than one unit needs a Redis-compatible store: relate valkey"
    )
    assert out.get_container(CONTAINER).service_statuses[SERVICE] == pebble.ServiceStatus.INACTIVE


def test_one_unit_needs_no_store(ctx):
    """FR-028: a single unit runs without a store."""
    out = ctx.run(ctx.on.config_changed(), _state(_container(), planned_units=1))
    assert SERVICE in out.get_container(CONTAINER).plan.services


def test_store_reaches_the_workload(ctx, store):
    """FR-026: units share state through the store."""
    out = ctx.run(ctx.on.config_changed(), _state(_container(), planned_units=3))
    env = out.get_container(CONTAINER).plan.services[SERVICE].environment
    assert env["REDIS_HOST"] == "valkey-primary"
    assert env["REDIS_PASSWORD"] == "pw"


def test_serving_units_take_turns(ctx, store, monkeypatch):
    """SC-009: with other units serving, a change waits for the restart lock."""
    requested = []
    monkeypatch.setattr(
        charm_module.RollingOpsManager,
        "request_async_lock",
        lambda self, callback_id, **kw: requested.append(callback_id),
    )
    out = ctx.run(
        ctx.on.config_changed(),
        _state(_running(), planned_units=3, relations={testing.PeerRelation("restart")}),
    )
    assert requested == ["restart"]
    planned = out.get_container(CONTAINER).plan.services[SERVICE].environment
    assert planned.get("LITELLM_CHARM_CONFIG_DIGEST") == "digest"
    assert out.unit_status == MaintenanceStatus("waiting to restart with the new configuration")


def test_unreachable_store_is_reported(ctx, store, monkeypatch):
    """FR-029: the units keep serving and say the store is unreachable."""

    def unreachable(*args, **kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr(charm_module.socket, "create_connection", unreachable)
    first = ctx.run(ctx.on.config_changed(), _state(_container(), planned_units=1))
    container = first.get_container(CONTAINER)
    container = dataclasses.replace(
        container,
        service_statuses={SERVICE: pebble.ServiceStatus.ACTIVE},
        check_infos=_running().check_infos,
    )
    out = ctx.run(ctx.on.update_status(), dataclasses.replace(first, containers={container}))
    assert out.unit_status == ActiveStatus("shared state store unreachable, limits apply per unit")


def test_leaving_unit_drains_and_keeps_serving(ctx, store, monkeypatch):
    """SC-009: a unit being removed leaves the Service once, then ignores its
    relations going away."""
    waits = []
    monkeypatch.setattr(charm_module, "_wait_for_probe", lambda: waits.append("probe"))
    database = _database()
    peers = _peers({"database-used": "true"})
    state = _state(
        _running(), planned_units=1, secret=_secret(DB_SECRET), relations={database, peers}
    )
    # In the peer relation, unit 0 departing is this unit.
    departed = ctx.run(ctx.on.relation_departed(peers, remote_unit=0, departing_unit=0), state)
    drain = departed.get_container(CONTAINER).get_filesystem(ctx) / DRAIN_FILE.lstrip("/")
    assert drain.exists()
    again = ctx.run(ctx.on.relation_departed(database, remote_unit=0, departing_unit=0), departed)
    out = ctx.run(ctx.on.relation_broken(database), again)
    assert waits == ["probe"]
    container = out.get_container(CONTAINER)
    assert container.service_statuses[SERVICE] == pebble.ServiceStatus.ACTIVE
    assert out.unit_status == MaintenanceStatus("leaving")


def test_another_unit_leaving_reconciles(ctx, store):
    """Another unit leaving the peer relation is an ordinary change."""
    peers = testing.PeerRelation("litellm-peers", peers_data={1: {}})
    out = ctx.run(
        ctx.on.relation_departed(peers, remote_unit=1, departing_unit=1),
        _state(_container(), planned_units=1, relations={peers}),
    )
    assert SERVICE in out.get_container(CONTAINER).plan.services


def test_start_waits_for_litellm(ctx, monkeypatch):
    """Start finishes only once LiteLLM is ready, even when nothing changed."""
    waited = []
    monkeypatch.setattr(charm_module, "_wait_ready", lambda timeout: waited.append(timeout))
    first = ctx.run(ctx.on.pebble_ready(_container()), _state(_container()))
    waited.clear()
    ctx.run(ctx.on.start(), first)
    assert waited


def test_restart_waits_to_rejoin_the_service(ctx, monkeypatch):
    """§8: a restart finishes only after the probe has seen the unit ready again,
    also when LiteLLM was stopped. A new pod's first configuration does not wait."""
    waits = []
    monkeypatch.setattr(charm_module, "_wait_for_probe", lambda: waits.append("probe"))
    ctx.run(ctx.on.pebble_ready(_container()), _state(_container()))
    assert waits == []
    ctx.run(ctx.on.config_changed(), _state(_running(), config={"log-level": "DEBUG"}))
    assert waits == ["probe"]
    stopped = dataclasses.replace(
        _running(), service_statuses={SERVICE: pebble.ServiceStatus.INACTIVE}
    )
    ctx.run(ctx.on.config_changed(), _state(stopped))
    assert waits == ["probe", "probe"]


def test_stranded_drain_file_is_removed(ctx, tmp_path):
    """A restart interrupted after draining does not keep the unit out for good."""
    first = ctx.run(ctx.on.config_changed(), _state(_container(), planned_units=1))
    drain_dir = tmp_path / "drain"
    drain_dir.mkdir()
    drain = drain_dir / os.path.basename(DRAIN_FILE)
    drain.write_text("")
    container = dataclasses.replace(
        first.get_container(CONTAINER),
        service_statuses={SERVICE: pebble.ServiceStatus.ACTIVE},
        check_infos=_running().check_infos,
        mounts={"drain": testing.Mount(location=os.path.dirname(DRAIN_FILE), source=drain_dir)},
    )
    out = ctx.run(ctx.on.update_status(), dataclasses.replace(first, containers={container}))
    assert not drain.exists()
    assert out.unit_status == ActiveStatus()


def test_applying_a_configuration_rechecks_the_store(ctx):
    """FR-029: an unreachable store reported before does not outlive a new configuration."""
    stale = testing.StoredState(owner_path="LiteLLMCharm", content={"store_unreachable": True})
    out = ctx.run(
        ctx.on.config_changed(),
        _state(_container(), planned_units=1, stored_states={stale}),
    )
    assert out.unit_status == ActiveStatus()
