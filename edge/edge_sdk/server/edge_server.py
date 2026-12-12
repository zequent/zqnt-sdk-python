"""
EdgeServer - wraps the generated EdgeAdapterService gRPC servicer and
delegates every call to the user's EdgeAdapter implementation.

Usage (minimal)::

    server = EdgeServer(adapter=MyAdapter(), port=50051)
    asyncio.run(server.serve())

Usage with automatic service discovery registration::

    server = EdgeServer(
        adapter=MyAdapter(),
        port=50051,
        registration=RegistrationConfig(
            endpoint="grpc://my-adapter.internal:50051",
            asset_type=AssetType.DOCK,
            asset_vendor=AssetVendor.DJI,
            redis_url="redis://redis:6379",
        ),
    )
    asyncio.run(server.serve())
"""

import asyncio
import dataclasses
import logging
from datetime import UTC
from typing import Any, cast

import grpc
import grpc.aio
from google.protobuf import empty_pb2, timestamp_pb2
from zqnt_api.core import EdgeEndpointDTO
from zqnt_api.generated.zqnt import common_pb2, edge_pb2, edge_pb2_grpc

from ..adapter.base import EdgeAdapter
from ..auth import EdgeAuthConfig, PlatformAuthServerInterceptor
from ..client.edge_gateway import EdgeGatewayClient
from ..internal_tls import InternalTls
from ..models.common import (
    AssetAirConditionerState,
    AssetType,
    AssetVendor,
    EdgeResponse,
    ErrorCode,
    ErrorMessage,
    RequestContext,
    proto_enum_lookup,
    proto_enum_name,
)
from ..node import EdgeNodeConfig, bind_adapter_socket, remove_adapter_socket, warn_unverified_commands
from . import edge_server_v3
from ._converters import (
    capabilities_to_proto,
    custom_command_response_to_proto,
    edge_response_to_proto,
    proto_to_asset,
    proto_to_change_lens,
    proto_to_change_zoom,
    proto_to_coordinates,
    proto_to_custom_command,
    proto_to_live_stream_start,
    proto_to_live_stream_stop,
    proto_to_manual_control_input,
    proto_to_manual_control_request,
    proto_to_request_context,
    proto_to_return_to_home,
)
from .capability_reporter import CapabilityReporter

EDGE_ENDPOINTS_KEY = "zqnt:edge-endpoints:{vendor}"


@dataclasses.dataclass
class RegistrationConfig:
    """
    Configuration for automatic edge endpoint registration in Redis on startup.

    The SDK registers an ``EdgeEndpointDTO`` in Redis when the server starts
    (``online=True``) and marks it offline when the server stops (``online=False``).
    This makes the adapter discoverable by the platform's client-side load balancer.

    Args:
        endpoint:     The gRPC endpoint other services use to reach this adapter
                      (e.g. ``"grpc://my-adapter.internal:50051"``).
        asset_type:   Type of asset this adapter manages.
        asset_vendor: Vendor of the asset.
        redis_url:    Redis connection URL (e.g. ``"redis://redis:6379"``).

    Redis key format (matches Java CacheKeys.EDGE_ENDPOINTS)::

        zqnt:edge-endpoints:{VENDOR}   e.g. "zqnt:edge-endpoints:DJI"

    Environment variable alternative — use :meth:`from_env` to read everything
    from environment variables (recommended for Kubernetes deployments)::

        registration=RegistrationConfig.from_env()

    Expected env vars::

        EDGE_ENDPOINT   grpc://my-adapter.internal:50051
        ASSET_TYPE      ASSET_TYPE_AIRCRAFT    # proto-style full name
        ASSET_VENDOR    ASSET_VENDOR_MAVLINK   # proto-style full name
        REDIS_URL       redis://redis:6379
    """

    endpoint: str
    asset_type: AssetType
    asset_vendor: AssetVendor
    redis_url: str

    @classmethod
    def from_env(cls) -> "RegistrationConfig":
        """Build from environment variables (recommended for Kubernetes)."""
        import os

        return cls(
            endpoint=os.environ["EDGE_ENDPOINT"],
            asset_type=proto_enum_lookup(AssetType, os.environ["ASSET_TYPE"]),
            asset_vendor=proto_enum_lookup(AssetVendor, os.environ["ASSET_VENDOR"]),
            redis_url=os.environ.get("REDIS_URL", "redis://localhost:6379"),
        )


logger = logging.getLogger(__name__)


def _ok_or_error(response: EdgeResponse, ctx_tid: str, ctx_sn: str):
    return edge_response_to_proto(response, edge_pb2, timestamp_pb2, empty_pb2, common_pb2)


def _error_proto(tid: str, sn: str, exc: Exception):
    resp = EdgeResponse.fail(tid, sn, ErrorMessage(str(exc), ErrorCode.ASSET_ERROR))
    return edge_response_to_proto(resp, edge_pb2, timestamp_pb2, empty_pb2, common_pb2)


class _EdgeAdapterServicer(edge_pb2_grpc.EdgeAdapterServiceServicer):
    """gRPC servicer that delegates to the user-supplied EdgeAdapter."""

    def __init__(self, adapter: EdgeAdapter) -> None:
        self._adapter = adapter

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _assert_supported(self, method_name: str, context) -> None:
        """
        Abort with UNIMPLEMENTED if the adapter cannot serve *method_name*.

        Delegates to :meth:`EdgeAdapter.supports_method`, which counts a registered command
        handler as an implementation. Checking only for an overridden method here is what used to
        make every ``register_command`` declaration unreachable: the adapter advertised the
        command through ``get_capabilities`` and then answered the call with UNIMPLEMENTED,
        because the inherited method body that dispatches to the handler is, by definition, not
        an override.
        """
        if not self._adapter.supports_method(method_name):
            await context.abort(
                grpc.StatusCode.UNIMPLEMENTED,
                f"{method_name} is not supported by this adapter",
            )

    async def _handle_call(self, ctx: RequestContext, coro: Any):
        """
        Await *coro*, convert the result to a proto EdgeResponse.
        Any exception from the adapter is caught and returned as an error response
        instead of crashing the gRPC call.
        """
        try:
            result = await coro
            return _ok_or_error(result, ctx.tid, ctx.sn)
        except Exception as exc:
            logger.exception("Adapter error [tid=%s sn=%s]", ctx.tid, ctx.sn)
            return _error_proto(ctx.tid, ctx.sn, exc)

    # ------------------------------------------------------------------
    # Capability
    # ------------------------------------------------------------------

    async def GetCapabilities(self, request, context):
        try:
            caps = await self._adapter.get_capabilities(
                sn=request.sn,
                asset_id=request.asset_id if request.HasField("asset_id") else None,
            )
            return common_pb2.AssetCapabilitiesResponse(
                capabilities=capabilities_to_proto(caps, common_pb2, timestamp_pb2),
            )
        except Exception as exc:
            logger.exception("GetCapabilities error")
            return common_pb2.AssetCapabilitiesResponse(
                error=common_pb2.GlobalErrorMessage(
                    error_message=str(exc),
                    error_code=cast(common_pb2.ErrorCode, int(ErrorCode.SDK_ERROR)),
                )
            )

    # ------------------------------------------------------------------
    # Flight control
    # ------------------------------------------------------------------

    async def TakeOff(self, request, context):
        await self._assert_supported("take_off", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(ctx, self._adapter.take_off(ctx, proto_to_coordinates(request.coordinate)))

    async def GoTo(self, request, context):
        await self._assert_supported("go_to", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(ctx, self._adapter.go_to(ctx, proto_to_coordinates(request.coordinate)))

    async def ReturnToHome(self, request, context):
        await self._assert_supported("return_to_home", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(
            ctx,
            self._adapter.return_to_home(ctx, proto_to_return_to_home(request.request)),
        )

    # ------------------------------------------------------------------
    # Manual control
    # ------------------------------------------------------------------

    async def EnterManualControl(self, request, context):
        await self._assert_supported("enter_manual_control", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(
            ctx,
            self._adapter.enter_manual_control(ctx, proto_to_manual_control_request(request.request)),
        )

    async def ExitManualControl(self, request, context):
        await self._assert_supported("exit_manual_control", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(
            ctx,
            self._adapter.exit_manual_control(ctx, proto_to_manual_control_request(request.request)),
        )

    async def ManualControlInput(self, request_iterator, context):
        await self._assert_supported("manual_control_input", context)

        # Peek the first message to build ctx before calling the adapter.
        # Previously ctx was set lazily inside the generator (nonlocal), but the
        # adapter received _dummy_ctx() (empty sn) before any iteration happened.
        try:
            first_req = await request_iterator.__anext__()
        except StopAsyncIteration:
            return _ok_or_error(EdgeResponse.ok("", ""), "", "")

        ctx = proto_to_request_context(first_req.base)

        async def _input_gen():
            yield proto_to_manual_control_input(first_req.request)
            async for req in request_iterator:
                yield proto_to_manual_control_input(req.request)

        try:
            result = await self._adapter.manual_control_input(ctx, _input_gen())
            return _ok_or_error(result, ctx.tid, ctx.sn)
        except Exception as exc:
            logger.exception("Adapter error in ManualControlInput [tid=%s sn=%s]", ctx.tid, ctx.sn)
            return _error_proto(ctx.tid, ctx.sn, exc)

    # ------------------------------------------------------------------
    # Gimbal & camera
    # ------------------------------------------------------------------

    async def LookAt(self, request, context):
        await self._assert_supported("look_at", context)
        ctx = proto_to_request_context(request.base)
        payload_index = request.payload_index if request.HasField("payload_index") else None
        locked = request.locked if request.HasField("locked") else None
        return await self._handle_call(
            ctx,
            self._adapter.look_at(ctx, proto_to_coordinates(request.coordinate), payload_index, locked),
        )

    async def TakePhoto(self, request, context):
        await self._assert_supported("take_photo", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(ctx, self._adapter.take_photo(ctx))

    async def EnableGimbalTracking(self, request, context):
        await self._assert_supported("enable_gimbal_tracking", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(ctx, self._adapter.enable_gimbal_tracking(ctx, request.enabled))

    # ------------------------------------------------------------------
    # Detection  (server-streaming)
    # ------------------------------------------------------------------

    async def GetDetections(self, request, context: grpc.aio.ServicerContext):
        await self._assert_supported("get_detections", context)
        ctx = proto_to_request_context(request.base)
        stream_url = request.stream_url if request.HasField("stream_url") else None
        try:
            async for detection in self._adapter.get_detections(ctx, stream_url):
                results = [
                    common_pb2.DetectionResult(
                        object_id=d.object_id,
                        object_type=d.object_type,
                        confidence=d.confidence,
                        bounding_box=common_pb2.BoundingBox(
                            x=d.bounding_box.x,
                            y=d.bounding_box.y,
                            width=d.bounding_box.width,
                            height=d.bounding_box.height,
                        )
                        if d.bounding_box is not None
                        else None,
                    )
                    for d in detection.detections
                ]
                yield common_pb2.DetectionBatch(base=request.base, detections=results)
        except NotImplementedError:
            await context.abort(
                grpc.StatusCode.UNIMPLEMENTED,
                "GetDetections is not supported by this adapter",
            )
        except Exception as exc:
            logger.exception("Error in GetDetections [tid=%s]", ctx.tid)
            await context.abort(grpc.StatusCode.INTERNAL, str(exc))

    # ------------------------------------------------------------------
    # Dock operations
    # ------------------------------------------------------------------

    async def OpenCover(self, request, context):
        await self._assert_supported("open_cover", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(ctx, self._adapter.open_cover(ctx))

    async def CloseCover(self, request, context):
        await self._assert_supported("close_cover", context)
        ctx = proto_to_request_context(request.base)
        force = request.force if request.HasField("force") else None
        return await self._handle_call(ctx, self._adapter.close_cover(ctx, force))

    async def StartCharging(self, request, context):
        await self._assert_supported("start_charging", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(ctx, self._adapter.start_charging(ctx))

    async def StopCharging(self, request, context):
        await self._assert_supported("stop_charging", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(ctx, self._adapter.stop_charging(ctx))

    # ------------------------------------------------------------------
    # Asset management
    # ------------------------------------------------------------------

    async def RebootAsset(self, request, context):
        await self._assert_supported("reboot_asset", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(ctx, self._adapter.reboot_asset(ctx))

    async def BootUpSubAsset(self, request, context):
        await self._assert_supported("boot_up_sub_asset", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(ctx, self._adapter.boot_up_sub_asset(ctx))

    async def BootDownSubAsset(self, request, context):
        await self._assert_supported("boot_down_sub_asset", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(ctx, self._adapter.boot_down_sub_asset(ctx))

    async def RegisterAsset(self, request, context):
        await self._assert_supported("register_asset", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(ctx, self._adapter.register_asset(ctx, proto_to_asset(request.asset_dto)))

    async def DeRegisterAsset(self, request, context):
        await self._assert_supported("deregister_asset", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(ctx, self._adapter.deregister_asset(ctx))

    # ------------------------------------------------------------------
    # Debug & maintenance
    # ------------------------------------------------------------------

    async def EnterOrCloseRemoteDebugMode(self, request, context):
        await self._assert_supported("enter_or_close_remote_debug_mode", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(
            ctx,
            self._adapter.enter_or_close_remote_debug_mode(ctx, request.enabled),
        )

    async def ChangeAcMode(self, request, context):
        await self._assert_supported("change_ac_mode", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(
            ctx,
            self._adapter.change_ac_mode(ctx, AssetAirConditionerState(request.mode)),
        )

    # ------------------------------------------------------------------
    # Live stream
    # ------------------------------------------------------------------

    async def StartLiveStream(self, request, context):
        await self._assert_supported("start_live_stream", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(
            ctx,
            self._adapter.start_live_stream(ctx, proto_to_live_stream_start(request.request)),
        )

    async def StopLiveStream(self, request, context):
        await self._assert_supported("stop_live_stream", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(
            ctx,
            self._adapter.stop_live_stream(ctx, proto_to_live_stream_stop(request.request)),
        )

    async def ChangeLens(self, request, context):
        await self._assert_supported("change_lens", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(ctx, self._adapter.change_lens(ctx, proto_to_change_lens(request.request)))

    async def ChangeZoom(self, request, context):
        await self._assert_supported("change_zoom", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(ctx, self._adapter.change_zoom(ctx, proto_to_change_zoom(request.request)))

    async def CapturePhoto(self, request, context):
        await self._assert_supported("capture_photo", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(ctx, self._adapter.capture_photo(ctx))

    async def StartRecording(self, request, context):
        await self._assert_supported("start_recording", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(ctx, self._adapter.start_recording(ctx))

    async def StopRecording(self, request, context):
        await self._assert_supported("stop_recording", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(ctx, self._adapter.stop_recording(ctx))

    # ------------------------------------------------------------------
    # Task operations
    # ------------------------------------------------------------------

    async def PrepareTask(self, request, context):
        await self._assert_supported("prepare_task", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(ctx, self._adapter.prepare_task(ctx, request.task_id))

    async def StartTask(self, request, context):
        await self._assert_supported("start_task", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(ctx, self._adapter.start_task(ctx, request.task_id))

    async def StopTask(self, request, context):
        await self._assert_supported("stop_task", context)
        ctx = proto_to_request_context(request.base)
        return await self._handle_call(ctx, self._adapter.stop_task(ctx, request.task_id))

    async def SendCustomCommand(self, request, context):
        await self._assert_supported("send_custom_command", context)
        ctx = proto_to_request_context(request.base)
        cmd = proto_to_custom_command(request)
        try:
            result = await self._adapter.execute_v2_command(ctx, cmd)
            return custom_command_response_to_proto(result, edge_pb2, timestamp_pb2, empty_pb2, common_pb2)
        except Exception as exc:
            logger.exception("Adapter error in SendCustomCommand [tid=%s sn=%s]", ctx.tid, ctx.sn)
            from ..models.common import CustomCommandResponse, ErrorCode, ErrorMessage

            err_resp = CustomCommandResponse.fail(
                ctx.tid,
                ctx.sn,
                cmd.command_type,
                ErrorMessage(str(exc), ErrorCode.ASSET_ERROR),
            )
            return custom_command_response_to_proto(err_resp, edge_pb2, timestamp_pb2, empty_pb2, common_pb2)


def _dummy_ctx() -> RequestContext:
    from datetime import datetime

    return RequestContext(tid="", sn="", timestamp=datetime.now(tz=UTC))


# ---------------------------------------------------------------------------
# Public server class
# ---------------------------------------------------------------------------


class EdgeServer:
    """
    gRPC server that exposes your EdgeAdapter implementation as an
    ``EdgeAdapterService`` endpoint.

    Also registers the standard gRPC health check service
    (``grpc.health.v1.Health``) so Kubernetes liveness/readiness probes work
    out of the box.

    If *registration* is provided, the server automatically registers the
    adapter endpoint in Redis on startup and marks it offline on stop —
    no manual steps needed in the adapter implementation.

    Args:
        adapter:       Your :class:`~edge_sdk.EdgeAdapter` subclass instance.
        port:          TCP port to listen on (default 50051).
        host:          Bind address (default ``[::]`` = all interfaces).
        registration:  Optional :class:`RegistrationConfig` for automatic
                       service-discovery registration in Redis.
        auth:          Who may call this server (see :mod:`edge_sdk.auth`). Default: from the
                       environment — the platform's public key, or the dev-only disable switch.
                       Without either, every command is refused.
        gateway:       Optional :class:`~edge_sdk.client.edge_gateway.EdgeGatewayClient`
                       (remote-control). With it the adapter's capabilities are reported on start
                       and whenever they change (:meth:`EdgeAdapter.reported_asset_sns`).
        node:          Optional :class:`~edge_sdk.node.EdgeNodeConfig`: attach to a local Edge Node.
                       The server then listens on the adapter socket only (not on host/port), writes
                       nothing to Redis and does not verify the platform's token for Unix socket peers
                       (see :mod:`edge_sdk.node`).
        internal_tls:  Default: from the environment. With a certificate the server also listens
                       over TLS on its port, requires the platform's client certificate and
                       registers that endpoint (see :mod:`edge_sdk.internal_tls`).

    Example::

        server = EdgeServer(
            adapter=MyAdapter(),
            port=50051,
            registration=RegistrationConfig(
                endpoint="grpc://my-adapter.internal:50051",
                asset_type=AssetType.DOCK,
                asset_vendor=AssetVendor.DJI,
                redis_url="redis://redis:6379",
            ),
        )
        asyncio.run(server.serve())
    """

    def __init__(
        self,
        adapter: EdgeAdapter,
        port: int = 50051,
        host: str = "[::]",
        registration: RegistrationConfig | None = None,
        auth: EdgeAuthConfig | None = None,
        gateway: EdgeGatewayClient | None = None,
        node: EdgeNodeConfig | None = None,
        internal_tls: InternalTls | None = None,
    ) -> None:
        self._adapter = adapter
        self._tls = internal_tls if internal_tls is not None else InternalTls.from_env()
        self._node = node
        self._reporter = CapabilityReporter(adapter, gateway) if gateway is not None else None
        self._auth = auth if auth is not None else EdgeAuthConfig.from_env()
        self._port = port
        self._host = host
        self._registration = registration
        self._server: grpc.aio.Server | None = None
        self._health_servicer = None
        self._auth_interceptor: PlatformAuthServerInterceptor | None = None

    async def serve(self) -> None:
        """Start the server and block until it is terminated."""
        if self._node is not None:
            warn_unverified_commands(self._node)
        else:
            self._tls.check_server()
        # Only the platform may command the device: every call must carry its service token, except
        # from the local Edge Node over the adapter socket.
        self._auth_interceptor = PlatformAuthServerInterceptor(self._auth, trust_unix_peers=self._node is not None)
        self._auth_interceptor.start()
        self._server = grpc.aio.server(interceptors=[self._auth_interceptor])

        # Register EdgeAdapterService: v2 (typed RPCs, frozen) and v3 (ExecuteCommand only) side by
        # side on one port, both served from the same adapter and its registered commands.
        servicer = _EdgeAdapterServicer(self._adapter)  # pyright: ignore[reportAbstractUsage] - generated stubs mark every RPC abstract, the runtime base implements them
        edge_pb2_grpc.add_EdgeAdapterServiceServicer_to_server(servicer, self._server)
        edge_server_v3.add_to_server(self._adapter, self._server)

        # Register standard gRPC health check (used by k8s probes)
        try:
            from grpc_health.v1 import health, health_pb2, health_pb2_grpc

            self._health_servicer = health.HealthServicer()
            health_pb2_grpc.add_HealthServicer_to_server(self._health_servicer, self._server)
            self._health_servicer.set("", health_pb2.HealthCheckResponse.SERVING)
            self._health_servicer.set("EdgeAdapterService", health_pb2.HealthCheckResponse.SERVING)
            self._health_servicer.set("zqnt.edge.v3.EdgeAdapterService", health_pb2.HealthCheckResponse.SERVING)
            logger.debug("gRPC health check service registered")
        except ImportError:
            logger.warning(
                "grpcio-health-checking not installed - health check unavailable. "
                "Add grpcio-health-checking to your dependencies."
            )

        if self._node is not None:
            listen_addr = f"unix:{bind_adapter_socket(self._server, self._node)}"
        else:
            listen_addr = self._listen(self._server)
        await self._server.start()
        logger.info("EdgeServer listening on %s", listen_addr)

        if self._registration and self._node is not None:
            logger.info("Attached to an Edge Node: Redis endpoint registration skipped")
        elif self._registration:
            await self._register(online=True)
        if self._reporter is not None:
            await self._reporter.start()
        try:
            await self._server.wait_for_termination()
        except (asyncio.CancelledError, KeyboardInterrupt):
            await self.stop()
        finally:
            if self._node is not None:
                remove_adapter_socket(self._node)

    async def stop(self, grace: float = 5.0) -> None:
        """Gracefully stop the server."""
        if self._node is not None:
            remove_adapter_socket(self._node)
        if self._reporter is not None:
            await self._reporter.stop()
        if self._registration and self._node is None:
            await self._register(online=False)

        if self._health_servicer is not None:
            try:
                from grpc_health.v1 import health_pb2

                self._health_servicer.set("", health_pb2.HealthCheckResponse.NOT_SERVING)
                self._health_servicer.set("EdgeAdapterService", health_pb2.HealthCheckResponse.NOT_SERVING)
            except ImportError:
                pass
        if self._server:
            await self._server.stop(grace)
            logger.info("EdgeServer stopped")
        if self._auth_interceptor is not None:
            await asyncio.to_thread(self._auth_interceptor.close)

    def _listen(self, server: grpc.aio.Server) -> str:
        """The plaintext port unless TLS is required, the TLS port once there is a certificate."""
        addresses = []
        if not self._tls.require:
            plaintext = f"{self._host}:{self._port}"
            server.add_insecure_port(plaintext)
            addresses.append(plaintext)
        if self._tls.serves_tls:
            tls = f"{self._host}:{self._tls.port}"
            server.add_secure_port(tls, self._tls.server_credentials())
            addresses.append(f"{tls} (TLS)")
        return ", ".join(addresses)

    async def _register(self, *, online: bool) -> None:
        """
        Write (or update) the EdgeEndpointDTO in Redis under ``zqnt:edge-endpoints:{vendor}``,
        the key the platform's endpoint router reads (Java CacheKeys.EDGE_ENDPOINTS).
        """
        cfg = self._registration
        if cfg is None:
            return
        vendor = proto_enum_name(cfg.asset_vendor)  # e.g. "ASSET_VENDOR_MAVLINK"
        asset_type = proto_enum_name(cfg.asset_type)  # e.g. "ASSET_TYPE_AIRCRAFT"

        try:
            import redis.asyncio as aioredis
        except ImportError:
            logger.warning(
                "redis package not installed - endpoint registration skipped. "
                "Install with: pip install 'edge-python-sdk[redis]'"
            )
            return

        endpoint = self._tls.advertised_endpoint(cfg.endpoint)
        dto = EdgeEndpointDTO(endpoint=endpoint, online=online, asset_type=asset_type, asset_vendor=vendor)
        try:
            redis_kwargs = self._tls.redis_kwargs(cfg.redis_url)
            async with aioredis.from_url(cfg.redis_url, decode_responses=True, **redis_kwargs) as r:
                await r.set(EDGE_ENDPOINTS_KEY.format(vendor=vendor), dto.to_json())
        except Exception as exc:
            logger.error("Edge endpoint registration failed (online=%s): %s", online, exc)
            return

        if online:
            logger.info(
                "Edge endpoint registered [key=edge-endpoints:%s endpoint=%s type=%s]",
                vendor,
                endpoint,
                cfg.asset_type.name,
            )
        else:
            logger.info("Edge endpoint marked offline [key=edge-endpoints:%s]", vendor)
