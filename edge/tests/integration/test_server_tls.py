"""
With a certificate of its own the adapter serves the platform's commands over TLS: only a caller
with a client certificate from the installation's CA gets through, the registered endpoint says
grpcs://, and ZQNT_INTERNAL_TLS_REQUIRE closes the plaintext port.
"""

import asyncio
import json
import socket
from contextlib import suppress

import fakeredis
import grpc
import grpc.aio
import pytest
import pytest_asyncio
from cryptography.x509.oid import ExtendedKeyUsageOID
from zqnt_api.generated.zqnt import common_pb2, edge_pb2_grpc

from edge_sdk import AssetType, AssetVendor, EdgeAuthConfig, EdgeServer
from edge_sdk.internal_tls import InternalTls
from edge_sdk.server.edge_server import RegistrationConfig
from tests.certs import write_ca, write_issued
from tests.conftest import _TestAdapter


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("", 0))
        return s.getsockname()[1]


@pytest.fixture
def pki(tmp_path):
    ca, ca_key = write_ca(tmp_path)
    server = write_issued(tmp_path, ca, ca_key, "adapter", ExtendedKeyUsageOID.SERVER_AUTH)
    client = write_issued(tmp_path, ca, ca_key, "remote-control", ExtendedKeyUsageOID.CLIENT_AUTH)
    return ca, server, client


@pytest.fixture
def fake_redis(monkeypatch):
    import redis.asyncio as aioredis

    server = fakeredis.FakeServer()
    monkeypatch.setattr(
        aioredis, "from_url", lambda url, **kw: fakeredis.FakeAsyncRedis(server=server, decode_responses=True)
    )
    return fakeredis.FakeAsyncRedis(server=server, decode_responses=True)


@pytest_asyncio.fixture
async def start():
    servers = []

    async def run(tls: InternalTls, registration: RegistrationConfig | None = None) -> int:
        port = _free_port()
        server = EdgeServer(
            adapter=_TestAdapter(),
            port=port,
            host="127.0.0.1",
            registration=registration,
            auth=EdgeAuthConfig(disabled=True),
            internal_tls=tls,
        )
        task = asyncio.create_task(server.serve())
        servers.append((server, task))
        await asyncio.sleep(0.1)
        return port

    yield run
    for server, task in servers:
        await server.stop(grace=0)
        with suppress(asyncio.CancelledError, Exception):
            await task


def _tls(pki, port: int, *, require: bool = False) -> InternalTls:
    ca, (cert, key), _ = pki
    return InternalTls(
        enabled=True, ca_file=str(ca), cert_file=str(cert), key_file=str(key), port=port, require=require
    )


async def _capabilities(channel: grpc.aio.Channel):
    stub = edge_pb2_grpc.EdgeAdapterServiceStub(channel)
    return await asyncio.wait_for(stub.GetCapabilities(common_pb2.AssetCapabilitiesRequest(sn="TEST-001")), timeout=5)


def _secure(pki, port: int, *, client_cert: bool) -> grpc.aio.Channel:
    ca, _, (cert, key) = pki
    credentials = grpc.ssl_channel_credentials(
        root_certificates=ca.read_bytes(),
        private_key=key.read_bytes() if client_cert else None,
        certificate_chain=cert.read_bytes() if client_cert else None,
    )
    return grpc.aio.secure_channel(f"localhost:{port}", credentials)


async def test_the_platform_with_its_client_certificate_gets_through(pki, start):
    tls_port = _free_port()
    await start(_tls(pki, tls_port))
    async with _secure(pki, tls_port, client_cert=True) as channel:
        assert (await _capabilities(channel)).HasField("capabilities")


async def test_a_caller_without_a_client_certificate_is_refused(pki, start):
    tls_port = _free_port()
    await start(_tls(pki, tls_port))
    async with _secure(pki, tls_port, client_cert=False) as channel:
        with pytest.raises(grpc.aio.AioRpcError) as refused:
            await _capabilities(channel)
    assert refused.value.code() == grpc.StatusCode.UNAVAILABLE


async def test_the_plaintext_port_stays_until_required(pki, start):
    port = await start(_tls(pki, _free_port()))
    async with grpc.aio.insecure_channel(f"127.0.0.1:{port}") as channel:
        assert (await _capabilities(channel)).HasField("capabilities")


async def test_require_closes_the_plaintext_port(pki, start):
    tls_port = _free_port()
    port = await start(_tls(pki, tls_port, require=True))
    async with grpc.aio.insecure_channel(f"127.0.0.1:{port}") as channel:
        with pytest.raises(grpc.aio.AioRpcError) as refused:
            await _capabilities(channel)
    assert refused.value.code() == grpc.StatusCode.UNAVAILABLE
    async with _secure(pki, tls_port, client_cert=True) as channel:
        assert (await _capabilities(channel)).HasField("capabilities")


async def test_the_registered_endpoint_is_the_tls_one(pki, start, fake_redis):
    tls_port = _free_port()
    registration = RegistrationConfig(
        endpoint="grpc://ai-adapter:50051",
        asset_type=AssetType.SENSOR,
        asset_vendor=AssetVendor.ZQNT,
        redis_url="redis://redis:6379",
    )
    await start(_tls(pki, tls_port), registration)
    stored = json.loads(await fake_redis.get("zqnt:edge-endpoints:ASSET_VENDOR_ZQNT"))
    assert stored["endpoint"] == f"grpcs://ai-adapter:{tls_port}"


async def test_a_missing_key_stops_the_server_naming_the_variable(pki, tmp_path):
    ca, (cert, _), _ = pki
    tls = InternalTls(enabled=True, ca_file=str(ca), cert_file=str(cert), key_file=str(tmp_path / "nope.key"))
    server = EdgeServer(adapter=_TestAdapter(), port=_free_port(), auth=EdgeAuthConfig(disabled=True), internal_tls=tls)
    with pytest.raises(FileNotFoundError, match="ZQNT_INTERNAL_TLS_KEY"):
        await server.serve()


async def test_a_renewed_certificate_is_served_on_the_next_connection(pki, start, tmp_path):
    tls_port = _free_port()
    await start(_tls(pki, tls_port))
    ca, (cert, key), _ = pki
    renewed = tmp_path / "renewed"
    renewed.mkdir()
    _, ca_key = write_ca(renewed)
    new_cert, new_key = write_issued(renewed, ca, ca_key, "adapter", ExtendedKeyUsageOID.SERVER_AUTH)
    cert.write_bytes(new_cert.read_bytes())
    key.write_bytes(new_key.read_bytes())
    async with _secure(pki, tls_port, client_cert=True) as channel:
        with pytest.raises(grpc.aio.AioRpcError) as refused:
            await _capabilities(channel)
    assert refused.value.code() == grpc.StatusCode.UNAVAILABLE
