import json
from asyncio import wait_for
from contextlib import nullcontext
from copy import deepcopy
from typing import Any, Awaitable, Callable, Dict, List, Optional, Union

from aiohttp import ClientError

from hummingbot.core.api_throttler.async_request_context_base import AsyncRequestContextBase
from hummingbot.core.api_throttler.async_throttler_base import AsyncThrottlerBase
from hummingbot.core.engine_diagnostics import (
    observe_spot_quote_dispatch,
    observe_spot_quote_response,
    shutdown_read_lock,
    spot_transport_scope,
    submission_timing,
    timed_submission_lock,
)
from hummingbot.core.web_assistant.auth import AuthBase
from hummingbot.core.web_assistant.connections.data_types import RESTMethod, RESTRequest, RESTResponse
from hummingbot.core.web_assistant.connections.rest_connection import RESTConnection
from hummingbot.core.web_assistant.rest_post_processors import RESTPostProcessorBase
from hummingbot.core.web_assistant.rest_pre_processors import RESTPreProcessorBase

RESTErrorPolicy = Union[bool, Callable[[RESTResponse], Awaitable[bool]]]


class RESTAssistant:
    """A helper class to contain all REST-related logic.

    The class can be injected with additional functionality by passing a list of objects inheriting from
    the `RESTPreProcessorBase` and `RESTPostProcessorBase` classes. The pre-processors are applied to a request
    before it is sent out, while the post-processors are applied to a response before it is returned to the caller.
    """

    def __init__(
        self,
        connection: RESTConnection,
        throttler: AsyncThrottlerBase,
        rest_pre_processors: Optional[List[RESTPreProcessorBase]] = None,
        rest_post_processors: Optional[List[RESTPostProcessorBase]] = None,
        auth: Optional[AuthBase] = None,
    ):
        self._connection = connection
        self._rest_pre_processors = rest_pre_processors or []
        self._rest_post_processors = rest_post_processors or []
        self._auth = auth
        self._throttler = throttler

    async def execute_request(
        self,
        url: str,
        throttler_limit_id: str,
        params: Optional[Dict[str, Any]] = None,
        data: Optional[Dict[str, Any]] = None,
        method: RESTMethod = RESTMethod.GET,
        is_auth_required: bool = False,
        return_err: RESTErrorPolicy = False,
        timeout: Optional[float] = None,
        headers: Optional[Dict[str, Any]] = None,
    ) -> Union[str, Dict[str, Any]]:
        response = await self.execute_request_and_get_response(
            url=url,
            throttler_limit_id=throttler_limit_id,
            params=params,
            data=data,
            method=method,
            is_auth_required=is_auth_required,
            return_err=return_err,
            timeout=timeout,
            headers=headers,
        )
        response_json = await response.json()
        return response_json

    async def execute_request_and_get_response(
            self,
            url: str,
            throttler_limit_id: str,
            params: Optional[Dict[str, Any]] = None,
            data: Optional[Dict[str, Any]] = None,
            method: RESTMethod = RESTMethod.GET,
            is_auth_required: bool = False,
            return_err: RESTErrorPolicy = False,
            timeout: Optional[float] = None,
            headers: Optional[Dict[str, Any]] = None,
    ) -> RESTResponse:

        headers = headers or {}

        local_headers = {
            "Content-Type": ("application/json" if method != RESTMethod.GET else "application/x-www-form-urlencoded")}

        local_headers.update(headers)

        data = json.dumps(data) if data is not None else data

        request = RESTRequest(
            method=method,
            url=url,
            params=params,
            data=data,
            headers=local_headers,
            is_auth_required=is_auth_required,
            throttler_limit_id=throttler_limit_id
        )

        reservation = self._throttler.execute_task(limit_id=throttler_limit_id)
        trace_order = request.is_okx_order_submission
        wait_field = 'throttle_wait_ms' if trace_order else 'cancel_throttle_ms'
        trace_wait = trace_order or request.is_okx_order_cancellation
        if trace_wait:
            wait = timed_submission_lock(reservation, wait_field)
        elif method is RESTMethod.GET and is_auth_required:
            wait = shutdown_read_lock(reservation, throttler_limit_id)
        else:
            wait = reservation
        async with wait:
            if trace_order:
                response = await self.call(request=request, timeout=timeout, reservation=reservation)
            else:
                response = await self.call(request=request, timeout=timeout)

            if 400 <= response.status:
                accept_error = await return_err(response) if callable(return_err) else return_err
                if not accept_error:
                    try:
                        error_response = await response.text()
                    except (ClientError, OSError, UnicodeError):
                        # The status is already known when the body read fails.
                        error_response = "N/A"
                    error_text = "N/A" if "<html" in error_response else error_response
                    error = IOError(f"Error executing request {method.name} {url}. HTTP status is {response.status}. "
                                    f"Error: {error_text}")
                    if response.status in (429, 503):
                        retry_after = (getattr(response, "headers", None) or {}).get("Retry-After")
                        if retry_after is not None:
                            error.headers = {"Retry-After": retry_after}
                    raise error
            return response

    async def call(self, request: RESTRequest, timeout: Optional[float] = None, *,
                   reservation: Optional[AsyncRequestContextBase] = None) -> RESTResponse:
        request = deepcopy(request)
        request = await self._pre_process_request(request)
        request = await self._authenticate(request)
        from hummingbot.core.order_submission_guard import (
            SubmissionBlocked,
            after_rest,
            before_rest,
            completed_rest,
            failed_rest,
        )
        trace_order = request.is_okx_order_submission
        trace_transport = trace_order or request.is_okx_order_cancellation
        authority_field = 'final_authority_ms' if trace_order else 'cancel_authority_ms'
        headers_field = 'wire_headers_ms' if trace_order else 'cancel_headers_ms'
        with submission_timing('ready_to_dispatch_ms', finish_on_exit=False) if trace_order else nullcontext() as dispatched:
            with submission_timing(authority_field) if trace_transport else nullcontext():
                try:
                    context = await before_rest(request)
                except SubmissionBlocked:
                    # A local refusal cannot have reached the wire. Keep the
                    # charge for any error once dispatch becomes possible.
                    if trace_order and isinstance(reservation, AsyncRequestContextBase):
                        await reservation.release_unused()
                    raise
            if dispatched is not None:
                dispatched()
        try:
            if context is not None:
                timeout = min(timeout, 5) if timeout is not None else 5
            dispatch = observe_spot_quote_dispatch(request)
            with submission_timing(headers_field) if trace_transport else nullcontext():
                with spot_transport_scope(dispatch) if dispatch else nullcontext():
                    resp = await wait_for(self._connection.call(request), timeout)
            observe_spot_quote_response(dispatch)
            resp = await self._post_process_response(resp)
            with submission_timing('transport_receipt_ms') if trace_order else nullcontext():
                await after_rest(context, resp)
            return resp
        except BaseException:
            await failed_rest(context)
            raise
        finally:
            completed_rest(context)

    async def _pre_process_request(self, request: RESTRequest) -> RESTRequest:
        for pre_processor in self._rest_pre_processors:
            request = await pre_processor.pre_process(request)
        return request

    async def _authenticate(self, request: RESTRequest):
        if self._auth is not None and request.is_auth_required:
            request = await self._auth.rest_authenticate(request)
        return request

    async def _post_process_response(self, response: RESTResponse) -> RESTResponse:
        for post_processor in self._rest_post_processors:
            response = await post_processor.post_process(response)
        return response
