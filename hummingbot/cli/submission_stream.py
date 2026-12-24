"""Volatile Demo submission timing. Only the watchdog writes to this instance-local buffer."""
import json
import os
import secrets
import threading
from collections import deque

from aiohttp import web
from pydantic import BaseModel, ConfigDict, Field

from hummingbot.cli.admin_operations import process_identity
from hummingbot.logger.service_logging import ServiceFormatter

INTERNAL_PATH = '/internal/diagnostics/submissions'
PAGE_SIZE = 8
CURSOR = r'^[0-9a-f]{32}-[0-9]{1,20}$'


class SubmissionQuery(BaseModel):
    model_config = ConfigDict(extra='forbid')
    cursor: str | None = Field(default=None, pattern=r'^(tail|[0-9a-f]{32}-[0-9]{1,20})$')


class SubmissionRecord(BaseModel):
    model_config = ConfigDict(extra='forbid')
    revision: str
    owner_uuid: str
    owner_generation: int
    session_id: str | None
    message: str = Field(max_length=24576, pattern='^Engine diagnostic ')


class SubmissionPage(BaseModel):
    model_config = ConfigDict(extra='forbid')
    items: list[SubmissionRecord] = Field(max_length=PAGE_SIZE)
    next_cursor: str = Field(pattern=CURSOR)
    has_more: bool
    discontinuity: bool


class SubmissionStream:
    def __init__(self, host):
        self.host = host
        self.redact = ServiceFormatter('json', os.environ).redact
        self.stream = secrets.token_hex(16)
        self.lock = threading.Lock()
        self.records = deque(maxlen=128)
        self.position = 0

    def append(self, batch):
        # Failure must be observable as a gap, never a retry on the trading path.
        record = None
        try:
            owner = self.host.owner
            session = getattr(self.host.mm_session, 'id', None)
            message = 'Engine diagnostic ' + json.dumps(batch, separators=(',', ':'), allow_nan=False)
            if batch['event'] == 'order_submission_stages' and self.redact(message) == message:
                record = SubmissionRecord(revision=self.redact(self.host.revision),
                                          owner_uuid=self.redact(owner.owner_uuid) if owner else '-',
                                          owner_generation=owner.generation if owner else 0,
                                          session_id=self.redact(session) if session else None,
                                          message=message).model_dump()
        finally:
            with self.lock:
                self.position += 1
                self.records.append(record)

    def page(self, cursor):
        with self.lock:
            end, records = self.position, list(self.records)
        base = end - len(records)
        offset = end if cursor == 'tail' else base
        gap = False
        if cursor and cursor != 'tail':
            stream, value = cursor.split('-')
            offset = int(value)
            if stream != self.stream or not base <= offset <= end:
                gap, offset = True, base
        stop = min(end, offset + PAGE_SIZE)
        rows = records[offset - base:stop - base]
        return dict(items=[item for item in rows if item is not None], next_cursor=f'{self.stream}-{stop}',
                    has_more=stop < end, discontinuity=gap or None in rows)


def install_submission_stream(app, host, bind_host):
    if (bind_host != '127.0.0.1' or not host.settings.engine_diagnostics_enabled
            or process_identity(host)['trading_environment'] != 'demo'):
        return
    host.submission_stream = SubmissionStream(host)

    async def read(request):
        if host.runtime_diagnostics is None:
            raise web.HTTPServiceUnavailable()
        try:
            query = SubmissionQuery.model_validate(dict(request.query))
        except ValueError:
            raise web.HTTPBadRequest() from None
        return web.json_response(host.submission_stream.page(query.cursor), headers={'Cache-Control': 'no-store'})

    app.router.add_get(INTERNAL_PATH, read)
