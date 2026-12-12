"""
Internal TLS: reaching the platform over the installation's own CA
==================================================================

An installation with internal TLS (``ZQNT_INTERNAL_TLS=true`` on the core services) serves every
core gRPC API over TLS on a second port with a certificate from one CA per installation. An adapter
running inside such an installation sets the same two variables and every channel it opens to the
core (:func:`edge_sdk.auth.platform_channel`) is then TLS, the server certificate verified against
that CA and the dialled host name. Nothing else changes: the edge credential keeps authenticating
the adapter, and no client certificate is presented.

    ZQNT_INTERNAL_TLS      true/1/yes/on switches it on (default: off, plaintext as before)
    ZQNT_INTERNAL_TLS_CA   the CA certificate, PEM (default: /etc/zqnt/internal-tls/ca.crt)

The same CA verifies the platform's key set when ``ZQNT_PLATFORM_KEYS_URL`` is ``https://`` and
Redis when ``REDIS_URL`` is ``rediss://``. With the switch on and the CA file unreadable the
adapter fails at the first channel instead of silently talking plaintext.

The other direction, the platform's commands to the adapter, is encrypted once the adapter has a
certificate of its own from the installation's CA:

    ZQNT_INTERNAL_TLS_CERT     the adapter's certificate, PEM; set, the adapter serves its gRPC API
                               over TLS as well (default: unset, plaintext only)
    ZQNT_INTERNAL_TLS_KEY      its private key, PEM (default: tls.key next to the certificate)
    ZQNT_INTERNAL_TLS_PORT     the TLS port (default: 8443), next to the plaintext one
    ZQNT_INTERNAL_TLS_REQUIRE  true closes the plaintext port

The TLS port accepts only callers presenting a client certificate from the same CA, which the core
services do: the adapter knows it is the platform before it reads the call's token. The endpoint
registered for the platform becomes ``grpcs://<host>:<TLS port>``, which the platform dials over
TLS and verifies against the CA and the host name. A renewed certificate is read for the next
connection without a restart.
"""

from __future__ import annotations

import dataclasses
import os
import ssl
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit

import grpc
import grpc.aio

ENABLED_ENV = "ZQNT_INTERNAL_TLS"
CA_ENV = "ZQNT_INTERNAL_TLS_CA"
CERT_ENV = "ZQNT_INTERNAL_TLS_CERT"
KEY_ENV = "ZQNT_INTERNAL_TLS_KEY"
PORT_ENV = "ZQNT_INTERNAL_TLS_PORT"
REQUIRE_ENV = "ZQNT_INTERNAL_TLS_REQUIRE"
DEFAULT_CA_FILE = "/etc/zqnt/internal-tls/ca.crt"
DEFAULT_PORT = 8443

_TRUE = {"1", "true", "yes", "on"}


def _is_true(value: str | None) -> bool:
    return (value or "").strip().lower() in _TRUE


@dataclasses.dataclass(frozen=True)
class InternalTls:
    """
    Whether channels into the platform use TLS, and the CA that vouches for the platform.

    Attributes:
        enabled:    TLS to the core services (``ZQNT_INTERNAL_TLS``).
        ca_file:    The installation's CA certificate, PEM (``ZQNT_INTERNAL_TLS_CA``).
        cert_file:  The adapter's own certificate (``ZQNT_INTERNAL_TLS_CERT``); None serves plaintext only.
        key_file:   Its private key (``ZQNT_INTERNAL_TLS_KEY``, default ``tls.key`` next to the certificate).
        port:       The TLS port (``ZQNT_INTERNAL_TLS_PORT``).
        require:    No plaintext port (``ZQNT_INTERNAL_TLS_REQUIRE``).
    """

    enabled: bool = False
    ca_file: str = DEFAULT_CA_FILE
    cert_file: str | None = None
    key_file: str | None = None
    port: int = DEFAULT_PORT
    require: bool = False

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> InternalTls:
        source = os.environ if env is None else env
        cert_file = (source.get(CERT_ENV) or "").strip() or None
        key_file = (source.get(KEY_ENV) or "").strip() or None
        if cert_file and not key_file:
            key_file = os.path.join(os.path.dirname(cert_file), "tls.key")
        port = (source.get(PORT_ENV) or "").strip()
        try:
            tls_port = int(port) if port else DEFAULT_PORT
        except ValueError:
            raise ValueError(f"{PORT_ENV} must be a port number, was {port!r}") from None
        return cls(
            enabled=_is_true(source.get(ENABLED_ENV)),
            ca_file=(source.get(CA_ENV) or "").strip() or DEFAULT_CA_FILE,
            cert_file=cert_file,
            key_file=key_file,
            port=tls_port,
            require=_is_true(source.get(REQUIRE_ENV)),
        )

    @classmethod
    def off(cls) -> InternalTls:
        return cls(enabled=False)

    @property
    def serves_tls(self) -> bool:
        """The adapter's gRPC API is served over TLS (switch on and a certificate configured)."""
        return self.enabled and self.cert_file is not None

    def check_server(self) -> None:
        """Fails at start, naming the variable, when the TLS port cannot be served as configured."""
        if self.require and not self.serves_tls:
            raise ValueError(
                f"{REQUIRE_ENV} closes the plaintext port, but {ENABLED_ENV} and {CERT_ENV} are not both set"
            )
        if self.serves_tls:
            self._server_configuration()

    def server_credentials(self) -> grpc.ServerCredentials:
        """
        The TLS port's credentials: this adapter's certificate, a client certificate from the CA
        required. Certificate and key are re-read for a new connection once either file changes.
        """
        initial = self._server_configuration()
        seen = self._server_files_stamp()

        def fetch() -> Any:
            nonlocal seen
            stamp = self._server_files_stamp()
            if stamp == seen:
                return None
            try:
                configuration = self._server_configuration()
            except (OSError, ValueError):
                return None
            seen = stamp
            return configuration

        return grpc.dynamic_ssl_server_credentials(initial, fetch, require_client_authentication=True)

    def advertised_endpoint(self, endpoint: str) -> str:
        """The endpoint the platform dials: ``grpcs://<host>:<TLS port>`` while TLS is served."""
        if not self.serves_tls:
            return endpoint
        host = urlsplit(endpoint if "://" in endpoint else f"//{endpoint}").hostname or ""
        return f"grpcs://[{host}]:{self.port}" if ":" in host else f"grpcs://{host}:{self.port}"

    def _server_configuration(self) -> Any:
        return grpc.ssl_server_certificate_configuration(
            [(self._read(self.key_file, KEY_ENV), self._read(self.cert_file, CERT_ENV))],
            root_certificates=self.ca_bytes(),
        )

    def _server_files_stamp(self) -> tuple[float, ...]:
        stamps = []
        for path in (self.cert_file, self.key_file, self.ca_file):
            try:
                stamps.append(os.stat(path or "").st_mtime)
            except OSError:
                stamps.append(-1.0)
        return tuple(stamps)

    @staticmethod
    def _read(path: str | None, variable: str) -> bytes:
        try:
            with open(path or "", "rb") as f:
                data = f.read()
        except OSError as exc:
            raise FileNotFoundError(f"{path} ({variable}) cannot be read: {exc}") from exc
        if b"-----BEGIN" not in data:
            raise ValueError(f"{path} ({variable}) is not PEM")
        return data

    def ca_bytes(self) -> bytes:
        """The CA certificate; a clear error when the file is not there."""
        try:
            with open(self.ca_file, "rb") as f:
                data = f.read()
        except OSError as exc:
            raise FileNotFoundError(
                f"{ENABLED_ENV} is on but the CA certificate {self.ca_file} ({CA_ENV}) cannot be read: {exc}"
            ) from exc
        if b"-----BEGIN CERTIFICATE-----" not in data:
            raise ValueError(f"{self.ca_file} ({CA_ENV}) is not a PEM certificate")
        return data

    def channel_credentials(self) -> grpc.ChannelCredentials:
        """Channel credentials trusting the installation's CA (server verification only)."""
        return grpc.ssl_channel_credentials(root_certificates=self.ca_bytes())

    def aio_channel(
        self,
        target: str,
        options: Sequence[tuple[str, Any]] | None = None,
        interceptors: Sequence[grpc.aio.ClientInterceptor] | None = None,
    ) -> grpc.aio.Channel:
        """A channel to ``target``: TLS with the CA when enabled, plaintext otherwise."""
        if not self.enabled:
            return grpc.aio.insecure_channel(target, options=options, interceptors=interceptors)
        return grpc.aio.secure_channel(target, self.channel_credentials(), options=options, interceptors=interceptors)

    def ssl_context(self) -> ssl.SSLContext | None:
        """An SSL context trusting the system roots and the installation's CA; None when off."""
        if not self.enabled:
            return None
        context = ssl.create_default_context()
        try:
            context.load_verify_locations(cafile=self.ca_file)
        except (OSError, ssl.SSLError) as exc:
            raise FileNotFoundError(
                f"{ENABLED_ENV} is on but the CA certificate {self.ca_file} ({CA_ENV}) cannot be loaded: {exc}"
            ) from exc
        return context

    def redis_kwargs(self, url: str) -> dict[str, Any]:
        """Extra ``redis.asyncio.from_url`` arguments: the CA as trust root for a ``rediss://`` URL."""
        if self.enabled and urlsplit(url).scheme == "rediss":
            return {"ssl_ca_certs": self.ca_file}
        return {}
