"""Sandbox-hardening and retry/DLQ-decision tests (no Docker daemon needed).

Run with:  cd worker-service && python -m pytest tests -q
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.executor import DockerExecutor  # noqa: E402
from app.languages import build_specs  # noqa: E402
from app.queue_topology import (  # noqa: E402
    next_retry_headers,
    retry_count,
    should_retry,
)

SPECS = build_specs("img-python", "img-node", "img-java", "img-cpp")


def _executor(client=None):
    executor = DockerExecutor.__new__(DockerExecutor)
    executor.specs = SPECS
    executor.client = client
    return executor


# ------------------------------------------------------------- sandbox

def test_no_language_runs_as_root():
    for lang, spec in SPECS.items():
        assert spec.run_user not in ("root", "0", ""), lang


def test_sandbox_kwargs_are_hardened():
    executor = _executor()
    for lang, spec in SPECS.items():
        kwargs = executor._container_sandbox_kwargs(spec.run_user)
        assert kwargs["user"] == spec.run_user != "root"
        assert kwargs["cap_drop"] == ["ALL"], lang
        assert kwargs["security_opt"] == ["no-new-privileges:true"], lang
        assert kwargs["read_only"] is True, lang
        assert kwargs["network_mode"] == "none", lang
        # No socket / volume mounts into the sandbox, ever.
        assert "volumes" not in kwargs and "binds" not in kwargs, lang


def test_root_user_rejected_by_kwargs_and_run():
    executor = _executor()
    try:
        executor._container_sandbox_kwargs("root")
        raise AssertionError("expected ValueError for root user")
    except ValueError:
        pass

    executor.specs = {
        **SPECS,
        "python": SPECS["python"].__class__(
            image="img", run_user="root", stdin=True, command=["python", "-u", "-"]
        ),
    }
    result = executor.run("python", "print(1)")
    assert result.error and "root" in result.error


class _FakeSock:
    def __init__(self):
        self._sock = self
        self.sent = b""

    def sendall(self, data):
        self.sent += data

    def shutdown(self, how):
        pass

    def close(self):
        pass


class _FakeContainer:
    wait_error = None

    def __init__(self, create_kwargs):
        self.create_kwargs = create_kwargs
        self.exec_user = None
        self._sock = _FakeSock()

    def start(self):
        pass

    def kill(self):
        pass

    def remove(self, force=False):
        pass

    def attach_socket(self, params=None):
        return self._sock

    def wait(self, timeout=None):
        if self.wait_error is not None:
            raise self.wait_error
        return {"StatusCode": 0}

    def logs(self, stdout=True, stderr=False):
        return b"hello\n" if stdout else b""

    def exec_run(self, cmd, demux=False, user=None):
        self.exec_user = user

        class Res:
            output = (b"compiled-ok\n", b"")
            exit_code = 0

        return Res()


class _FakeContainers:
    def __init__(self):
        self.created = []

    def create(self, **kwargs):
        container = _FakeContainer(kwargs)
        self.created.append(container)
        return container


class _FakeClient:
    def __init__(self):
        self.containers = _FakeContainers()


def test_stdin_sandbox_created_with_hardened_kwargs():
    fake = _FakeClient()
    result = _executor(fake).run("python", "print('hello')")
    assert result.exit_code == 0 and result.stdout == "hello\n"
    kwargs = fake.containers.created[0].create_kwargs
    assert kwargs["user"] == "runner"
    assert kwargs["cap_drop"] == ["ALL"]
    assert kwargs["read_only"] is True
    assert kwargs["network_mode"] == "none"
    assert "volumes" not in kwargs


def test_wait_timeout_via_proxy_maps_to_timed_out():
    """container.wait() timeout via docker-socket-proxy raises
    requests ConnectionError("... Read timed out"), not ReadTimeout."""
    from requests.exceptions import ConnectionError as RequestsConnectionError

    fake = _FakeClient()
    original_create = fake.containers.create

    def create_then_timeout(**kwargs):
        container = original_create(**kwargs)
        container.wait_error = RequestsConnectionError(
            "HTTPConnectionPool(host='docker-socket-proxy', port=2375): Read timed out."
        )
        return container

    fake.containers.create = create_then_timeout
    result = _executor(fake).run("python", "while True: pass")
    assert result.timed_out is True
    assert result.exit_code == -1


def test_compiled_sandbox_created_nonroot_readonly():
    fake = _FakeClient()
    for lang, code in (("cpp", "int main(){return 0;}"), ("java", "class Main{}")):
        result = _executor(fake).run(lang, code)
        assert result.exit_code == 0, (lang, result)
    create_kwargs_list = [c.create_kwargs for c in fake.containers.created]
    for kwargs in create_kwargs_list:
        assert kwargs["user"] == "runner"
        assert kwargs["cap_drop"] == ["ALL"]
        assert kwargs["read_only"] is True
        assert "/tmp" in kwargs["tmpfs"]
        assert "exec" in kwargs["tmpfs"]["/tmp"]
    # exec_run also runs as the non-root sandbox user.
    assert all(c.exec_user == "runner" for c in fake.containers.created)


# --------------------------------------------------------- retry / DLQ

def test_retry_count_parsing():
    assert retry_count(None) == 0
    assert retry_count({}) == 0
    assert retry_count({"x-retry-count": 2}) == 2
    assert retry_count({"x-retry-count": "3"}) == 3
    assert retry_count({"x-retry-count": "junk"}) == 0


def test_retry_limit_decision():
    assert should_retry({}, max_retries=3) is True
    assert should_retry({"x-retry-count": 2}, max_retries=3) is True
    assert should_retry({"x-retry-count": 3}, max_retries=3) is False
    assert should_retry({"x-retry-count": 9}, max_retries=3) is False


def test_next_retry_headers_increment_and_preserve():
    headers = next_retry_headers({"x-retry-count": 1, "other": "keep"})
    assert headers == {"x-retry-count": 2, "other": "keep"}
    assert next_retry_headers(None) == {"x-retry-count": 1}
