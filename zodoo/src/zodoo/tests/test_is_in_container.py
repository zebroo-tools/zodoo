from types import SimpleNamespace

import pytest

from zodoo import tools


@pytest.fixture
def plain_host(monkeypatch):
    """No /.dockerenv and a cgroup v2 root entry - what an EKS pod with
    containerd looks like, and also what a normal host looks like."""
    monkeypatch.setattr(tools.Path, "exists", lambda self: False)
    monkeypatch.setattr(
        tools.Path, "read_text", lambda self, *a, **kw: "0::/\n"
    )
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST", raising=False)


def test_plain_host_is_not_a_container(plain_host):
    assert tools._is_in_container() is False


def test_kubernetes_pod_is_a_container(plain_host, monkeypatch):
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "172.20.0.1")
    assert tools._is_in_container() is True


def test_kubernetes_pod_reads_dbname_from_env(plain_host, monkeypatch):
    """The startup update asserts on config.dbname; without settings file
    the value has to come from the pod environment."""
    from zodoo.click_config import Config

    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "172.20.0.1")
    monkeypatch.setenv("DBNAME", "odoo")
    config = Config.__new__(Config)
    config.files = {}
    assert config.dbname == "odoo"


MARKERS = ["/.dockerenv", "/run/.containerenv"]


@pytest.mark.parametrize("marker", MARKERS)
def test_marker_files_of_docker_and_podman(plain_host, monkeypatch, marker):
    """Podman creates /run/.containerenv and no /.dockerenv."""
    monkeypatch.setattr(tools.Path, "exists", lambda self: str(self) == marker)
    assert tools._is_in_container() is True


def _rewrite_foreign_compose_file(monkeypatch, tmp_path, marker=None):
    """Run the guard on a compose file that was written on the host."""
    from zodoo import lib_composer

    compose = tmp_path / "docker-compose.yml"
    compose.write_text("source: /somewhere/else/.odoo/images\n")
    monkeypatch.delenv("ZODOO_ALLOW_CONTAINER_RECONFIG", raising=False)
    monkeypatch.setattr(
        tools.Path,
        "exists",
        lambda self: str(self) in (marker, str(compose)),
    )
    monkeypatch.setattr(
        tools.Path, "read_text", lambda self: open(self).read()
    )
    config = SimpleNamespace(files={"docker_compose": compose})
    lib_composer._abort_if_rewriting_from_foreign_container(config, {})


@pytest.mark.parametrize("marker", MARKERS)
def test_compose_guard_sees_docker_and_podman(
    plain_host, monkeypatch, tmp_path, marker
):
    with pytest.raises(SystemExit):
        _rewrite_foreign_compose_file(monkeypatch, tmp_path, marker)


@pytest.mark.parametrize("kubernetes", [False, True])
def test_compose_guard_stays_off_elsewhere(
    plain_host, monkeypatch, tmp_path, kubernetes
):
    """Neither on a plain host nor in a Kubernetes pod without marker file."""
    if kubernetes:
        monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.0.0.1")
        assert tools._is_in_container() is True
    _rewrite_foreign_compose_file(monkeypatch, tmp_path)
