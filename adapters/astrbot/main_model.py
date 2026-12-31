"""Per-provider availability and progress for the main SDK query only."""
import asyncio
import json
import math
import re
import time
from contextlib import aclosing
from dataclasses import dataclass

CONNECT_SECONDS = 15
FIRST_SECONDS = 180
IDLE_SECONDS = 90
BACKOFF = (300, 900, 1800, 3600)


@dataclass
class Availability:
    failures: int = 0
    until: float = 0
    issued: int = 0
    settled: int = -1
    streaming: bool = True

    def begin(self):
        # Multiple requests can start within one monotonic clock tick.
        self.issued += 1
        return self.issued

    def settle(self, started, success):
        # An older parallel check cannot overwrite a newer dialogue outcome.
        if started <= self.settled:
            return
        self.settled = started
        if success:
            self.failures = 0
            self.until = 0
        else:
            self.failures = min(self.failures + 1, len(BACKOFF))
            self.until = time.monotonic() + BACKOFF[self.failures - 1]


def availability(provider):
    # A provider instance belongs to exactly one member and credential lifetime.
    state = getattr(provider, '_fishbot_availability', None)
    if state is None:
        state = provider._fishbot_availability = Availability()
    return state


def retry_seconds(provider):
    state = getattr(provider, '_fishbot_availability', None)
    return max(0, math.ceil(state.until - time.monotonic())) if isinstance(state, Availability) else 0


def service_failure(error):
    import httpx
    from openai import APIConnectionError
    # The SDK also wraps failures raised by local request guards in
    # APIConnectionError. Only a transport cause indicates an outage.
    if isinstance(error, APIConnectionError) and error.__cause__ is not None:
        error = error.__cause__
    if isinstance(error, httpx.PoolTimeout):
        return False
    code = getattr(error, 'status_code', None)
    return (isinstance(error, (TimeoutError, ConnectionError, APIConnectionError, httpx.NetworkError,
                               httpx.TimeoutException, httpx.RemoteProtocolError))
            or isinstance(code, int) and (code in (404, 408, 429) or 500 <= code < 600))


def stream_rejected(error):
    body = getattr(error, 'body', None)
    if getattr(error, 'status_code', None) not in (400, 422) or not isinstance(body, dict):
        return False
    param = str(body.get('param') or '').split('.')[0]
    message = str(body.get('message') or '').lower()
    if param:
        return param in ('stream', 'stream_options')
    return bool(re.search(r'\b(?:stream|streaming|stream_options)\b', message) and
                any(s in message for s in ('not supported', 'unsupported', 'does not support', 'must be false')))


class MainRead:
    """One read in the calling task. Writer, cancellation and Lease stay with it."""
    def __init__(self, attempt):
        self.timer = asyncio.timeout(None)
        self.advanced = False
        self.json_reply = None
        self.control = attempt.get('runControl')

    def start(self):
        self.timer.reschedule(asyncio.get_running_loop().time() + FIRST_SECONDS)

    def progress(self):
        if self.timer.expired():
            return
        self.advanced = True
        self.timer.reschedule(asyncio.get_running_loop().time() + IDLE_SECONDS)
        if self.control:
            self.control.progress()

    async def receive(self, provider, payload, tools, options):
        from model_cache import observe_stream_chunk
        final = None
        # AstrBot mutates the top-level request when preparing tools/extra_body.
        async with aclosing(provider._query_stream(dict(payload), tools, **options)) as stream:
            async for part in stream:
                if part.is_chunk:
                    observe_stream_chunk(part)
                else:
                    final = part
        if self.json_reply is not None:
            # A compatible endpoint may ignore stream=true and return ordinary
            # JSON. Parse that same response, without submitting a second call.
            from openai.types.chat import ChatCompletion
            completion = ChatCompletion.model_validate_json(self.json_reply)
            final = await provider._parse_openai_completion(completion, tools)
        choices = getattr(getattr(final, 'raw_completion', None), 'choices', None)
        if not choices or not choices[0].finish_reason:
            from model_cache import stream_finish_reason
            if stream_finish_reason() in ('length', 'max_tokens'):
                raise RuntimeError('output_length_truncated')
            raise IncompleteStream('incomplete_model_stream')
        return final


class IncompleteStream(ConnectionError):
    pass


def validate_tool_calls(response):
    # The pinned parser substitutes {} for malformed arguments. Never dispatch
    # a partial function as a valid zero-argument action.
    choices = getattr(getattr(response, 'raw_completion', None), 'choices', None)
    if not choices:
        return
    for call in choices[0].message.tool_calls or ():
        if choices[0].finish_reason == 'length':
            raise ValueError('incomplete_tool_call')
        args = getattr(getattr(call, 'function', None), 'arguments', None)
        if isinstance(args, str) and args:
            args = json.loads(args)
        if args is not None and args != '' and not isinstance(args, dict):
            raise ValueError('invalid_tool_arguments')


async def query(provider, original, payload, tools, options, attempt, current):
    # AstrBot names this retries but counts attempts including the initial call.
    options['request_max_retries'] = 1
    state = availability(provider)
    started = state.begin()
    read = MainRead(attempt)
    attempt['mainRead'] = read
    if read.control:
        read.control.main_read = read.timer
    try:
        async with read.timer:
            read.start()
            if state.streaming:
                try:
                    response = await read.receive(provider, payload, tools, options)
                    if read.json_reply is not None and current() and started > state.settled:
                        state.streaming = False
                except Exception as error:
                    if read.advanced or not stream_rejected(error):
                        raise
                    # Only an explicit parameter refusal permits a nonstream
                    # request. Never replay a timeout, partial or unknown result.
                    if not current():
                        raise asyncio.CancelledError('stale_model_request')
                    if started > state.settled:
                        state.streaming = False
                    read.start()
                    response = await original(provider, payload, tools, **options)
            else:
                response = await original(provider, payload, tools, **options)
        if not current():
            raise asyncio.CancelledError('stale_model_result')
        validate_tool_calls(response)
        state.settle(started, True)
        return response
    except Exception as error:
        if read.timer.expired():
            attempt['timeoutPhase'] = 'stream_idle' if read.advanced else 'first_output'
        if current() and service_failure(error):
            state.settle(started, False)
        raise
    finally:
        if read.control:
            read.control.main_read = None
            read.control.progress()
        attempt.pop('mainRead', None)
