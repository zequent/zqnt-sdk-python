"""ZQNT_INTERNAL_TLS / ZQNT_INTERNAL_TLS_CA: how an adapter is told to reach the platform over TLS."""

import ssl

import grpc
import grpc.aio
import pytest

from edge_sdk.internal_tls import DEFAULT_CA_FILE, InternalTls
from tests.certs import write_self_signed


class TestFromEnv:
    def test_nothing_set_is_plaintext(self):
        tls = InternalTls.from_env({})
        assert tls == InternalTls(enabled=False, ca_file=DEFAULT_CA_FILE)
        assert not tls.enabled

    @pytest.mark.parametrize("value", ["true", "TRUE", " 1 ", "yes", "On"])
    def test_the_switch(self, value):
        assert InternalTls.from_env({"ZQNT_INTERNAL_TLS": value}).enabled

    @pytest.mark.parametrize("value", ["", "false", "0", "maybe"])
    def test_anything_else_stays_off(self, value):
        assert not InternalTls.from_env({"ZQNT_INTERNAL_TLS": value}).enabled

    def test_the_ca_path(self):
        tls = InternalTls.from_env({"ZQNT_INTERNAL_TLS": "true", "ZQNT_INTERNAL_TLS_CA": " /pki/ca.pem "})
        assert tls.ca_file == "/pki/ca.pem"

    def test_an_empty_ca_path_is_the_default(self):
        assert InternalTls.from_env({"ZQNT_INTERNAL_TLS_CA": ""}).ca_file == DEFAULT_CA_FILE

    def test_the_process_environment(self, monkeypatch):
        monkeypatch.setenv("ZQNT_INTERNAL_TLS", "true")
        monkeypatch.setenv("ZQNT_INTERNAL_TLS_CA", "/pki/ca.pem")
        assert InternalTls.from_env() == InternalTls(enabled=True, ca_file="/pki/ca.pem")


class TestCredentials:
    def test_a_missing_ca_file_fails_with_the_variable_named(self, tmp_path):
        tls = InternalTls(enabled=True, ca_file=str(tmp_path / "nope.crt"))
        with pytest.raises(FileNotFoundError, match="ZQNT_INTERNAL_TLS_CA"):
            tls.channel_credentials()
        with pytest.raises(FileNotFoundError, match="ZQNT_INTERNAL_TLS_CA"):
            tls.aio_channel("localhost:1")

    def test_a_file_that_is_no_certificate_fails(self, tmp_path):
        bogus = tmp_path / "ca.crt"
        bogus.write_text("not a certificate")
        with pytest.raises(ValueError, match="ZQNT_INTERNAL_TLS_CA"):
            InternalTls(enabled=True, ca_file=str(bogus)).channel_credentials()

    def test_credentials_from_a_generated_ca(self, tmp_path):
        cert, _ = write_self_signed(tmp_path)
        assert isinstance(InternalTls(enabled=True, ca_file=str(cert)).channel_credentials(), grpc.ChannelCredentials)

    async def test_off_is_a_plaintext_channel_without_touching_the_file(self, tmp_path):
        channel = InternalTls(enabled=False, ca_file=str(tmp_path / "nope.crt")).aio_channel("localhost:1")
        assert isinstance(channel, grpc.aio.Channel)
        await channel.close(None)


class TestSslContext:
    def test_off_is_none(self):
        assert InternalTls.off().ssl_context() is None

    def test_on_trusts_the_ca_next_to_the_system_roots(self, tmp_path):
        cert, _ = write_self_signed(tmp_path)
        context = InternalTls(enabled=True, ca_file=str(cert)).ssl_context()
        assert isinstance(context, ssl.SSLContext)
        assert context.verify_mode == ssl.CERT_REQUIRED
        subjects = [dict(x[0] for x in c["subject"]) for c in context.get_ca_certs()]  # pyright: ignore[reportArgumentType, reportCallIssue] - typeshed types every certificate field as one union
        assert {"commonName": "localhost"} in subjects

    def test_on_with_a_missing_file_fails(self, tmp_path):
        with pytest.raises(FileNotFoundError, match="ZQNT_INTERNAL_TLS_CA"):
            InternalTls(enabled=True, ca_file=str(tmp_path / "nope.crt")).ssl_context()


class TestRedis:
    def test_rediss_gets_the_ca(self):
        tls = InternalTls(enabled=True, ca_file="/pki/ca.pem")
        assert tls.redis_kwargs("rediss://:secret@redis:6380") == {"ssl_ca_certs": "/pki/ca.pem"}

    def test_redis_stays_as_it_is(self):
        assert InternalTls(enabled=True, ca_file="/pki/ca.pem").redis_kwargs("redis://redis:6379") == {}

    def test_off_adds_nothing_even_for_rediss(self):
        assert InternalTls.off().redis_kwargs("rediss://redis:6380") == {}


class TestServing:
    def test_the_switch_alone_serves_plaintext_only(self):
        tls = InternalTls.from_env({"ZQNT_INTERNAL_TLS": "true"})
        assert not tls.serves_tls
        assert tls.advertised_endpoint("grpc://ai-adapter:50051") == "grpc://ai-adapter:50051"

    def test_a_certificate_without_the_switch_serves_plaintext_only(self):
        assert not InternalTls.from_env({"ZQNT_INTERNAL_TLS_CERT": "/pki/tls.crt"}).serves_tls

    def test_the_server_settings(self):
        tls = InternalTls.from_env(
            {
                "ZQNT_INTERNAL_TLS": "true",
                "ZQNT_INTERNAL_TLS_CERT": "/pki/tls.crt",
                "ZQNT_INTERNAL_TLS_PORT": "9443",
                "ZQNT_INTERNAL_TLS_REQUIRE": "true",
            }
        )
        assert tls.serves_tls
        assert (tls.key_file, tls.port, tls.require) == ("/pki/tls.key", 9443, True)

    def test_a_key_of_its_own(self):
        tls = InternalTls.from_env({"ZQNT_INTERNAL_TLS_CERT": "/pki/tls.crt", "ZQNT_INTERNAL_TLS_KEY": "/keys/a.key"})
        assert tls.key_file == "/keys/a.key"

    def test_a_bad_port_names_the_variable(self):
        with pytest.raises(ValueError, match="ZQNT_INTERNAL_TLS_PORT"):
            InternalTls.from_env({"ZQNT_INTERNAL_TLS_PORT": "tls"})

    @pytest.mark.parametrize(
        ("endpoint", "advertised"),
        [
            ("grpc://ai-adapter:50051", "grpcs://ai-adapter:8443"),
            ("ai-adapter:50051", "grpcs://ai-adapter:8443"),
            ("ai-adapter", "grpcs://ai-adapter:8443"),
            ("grpc://[fd00::1]:50051", "grpcs://[fd00::1]:8443"),
        ],
    )
    def test_the_advertised_endpoint_is_the_tls_port(self, endpoint, advertised):
        tls = InternalTls(enabled=True, cert_file="/pki/tls.crt", key_file="/pki/tls.key")
        assert tls.advertised_endpoint(endpoint) == advertised

    def test_require_without_a_certificate_fails_at_start(self):
        with pytest.raises(ValueError, match="ZQNT_INTERNAL_TLS_CERT"):
            InternalTls(enabled=True, require=True).check_server()

    def test_a_missing_certificate_names_the_variable(self, tmp_path):
        cert, _ = write_self_signed(tmp_path)
        tls = InternalTls(enabled=True, ca_file=str(cert), cert_file=str(tmp_path / "nope.crt"), key_file=str(cert))
        with pytest.raises(FileNotFoundError, match="ZQNT_INTERNAL_TLS_CERT"):
            tls.check_server()
