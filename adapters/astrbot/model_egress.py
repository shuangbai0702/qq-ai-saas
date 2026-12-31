"""Guard the actual SDK socket, not just the saved Base URL. Trusted plugins only."""
import asyncio,ipaddress,os,re,socket,time
from urllib.parse import urlsplit
import httpx,httpcore

MAX_RESPONSE_BYTES=1024*1024
# Repeated SSE envelopes count against the wire budget too. Keep the higher
# ceiling local to checkpoint and controlled main streams, never JSON bodies.
SUMMARY_SSE_BYTES=16*MAX_RESPONSE_BYTES

def response_byte_limit(wire,response):
    if (wire and (wire['attempt']['phase'] in ('small_summary','big_merge') or wire['attempt'].get('mainRead')) and response.is_success
            and response.headers.get('content-type','').partition(';')[0].strip().lower()=='text/event-stream'):
        return SUMMARY_SSE_BYTES
    return MAX_RESPONSE_BYTES

def dsh_user_agent():
    # Keep the identity contract in sync with packages/shared/model-attribution.ts.
    version=os.getenv('FISHBOT_DSH_HARNESS_VERSION','').strip()
    if len(version)>64 or not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.-]+)?',version):
        version='0.2.0-rc.2'
    return f'deepseek-harness/{version} (+https://github.com/deepseek-ai/deepseek-harness)'

class LimitedStream(httpx.AsyncByteStream):
    def __init__(self,stream,wire=None,status=None,limit=MAX_RESPONSE_BYTES,sse_summary=False,sse_observe=False):
        self.stream=stream;self.closed=False;self.wire=wire;self.status=status;self.limit=limit;self.sse_summary=sse_summary;self.sse_observe=sse_observe or sse_summary
    async def __aiter__(self):
        from model_cache import transport_result,observe_summary_sse_line
        size=0;sse_buf=b''
        try:
            async for chunk in self.stream:
                size+=len(chunk)
                if size>self.limit:
                    transport_result(self.wire,'failed','response_byte_limit',self.status)
                    raise httpx.ReadError('Model response exceeded the hosted byte limit')
                if self.wire:
                    value=self.wire['attempt']
                    value.setdefault('firstResponseMs',round((time.monotonic()-value['started'])*1000))
                    if self.sse_observe:
                        if self.sse_summary:
                            value['streamWireChunks']=value.get('streamWireChunks',0)+1
                            value['streamWireBytes']=size
                        sse_buf+=chunk
                        if b'\n' in sse_buf:
                            lines=sse_buf.split(b'\n')
                            sse_buf=lines.pop()
                            if len(sse_buf)>131072:sse_buf=b''
                            for raw in lines:
                                if b'data:' in raw:
                                    observe_summary_sse_line(self.wire,raw.decode('utf-8',errors='ignore'))
                        elif len(sse_buf)>131072:sse_buf=b''
                yield chunk
            if self.wire and self.sse_observe and b'data:' in sse_buf:
                observe_summary_sse_line(self.wire,sse_buf.decode('utf-8',errors='ignore'))
            transport_result(self.wire,'completed' if self.status and self.status<400 else 'failed',http_status=self.status)
        except BaseException as error:
            transport_result(self.wire,'canceled' if isinstance(error,asyncio.CancelledError) else 'failed',type(error).__name__,self.status)
            await self.aclose()
            raise
    async def aclose(self):
        if not self.closed:
            self.closed=True
            from model_cache import transport_result
            try:await self.stream.aclose()
            finally:transport_result(self.wire,'unknown','response_not_exhausted',self.status)

class GuardedTransport(httpx.AsyncHTTPTransport):
    async def handle_async_request(self,request):
        # Apply after SDK/default/extra headers, before observation and capture.
        # Retries use the same identity without touching serialized context.
        request.headers['User-Agent']=dsh_user_agent()
        from model_cache import observe_wire_request,transport_started,transport_result
        observe_wire_request(request)
        from model_request_capture import begin,CaptureStream
        capture=begin(request)
        # Bound decoded memory as well as wire bytes. A malicious provider must
        # not turn a tiny compressed reply into a shared-process memory bomb.
        request.headers['Accept-Encoding']='identity'
        wire=transport_started()
        read=wire['attempt'].get('mainRead') if wire else None
        if read:
            from main_model import FIRST_SECONDS,CONNECT_SECONDS
            limits=dict(request.extensions.get('timeout') or {})
            limits.update(connect=CONNECT_SECONDS,read=FIRST_SECONDS)
            request.extensions['timeout']=limits
            from model_cache import record_diagnostic
            record_diagnostic(wire['attempt'].get('lease'),{'kind':'main_timeout_budget','phase':wire['attempt']['phase'],'attemptId':wire['attempt']['attemptId'],
                'connectTimeoutSeconds':CONNECT_SECONDS,'readTimeoutSeconds':FIRST_SECONDS})
        elif wire and wire['attempt']['phase'] in ('small_summary','big_merge'):
            from model_cache import SUMMARY_READ_IDLE_SECONDS
            # Per-request extension only; never mutate a shared provider/client
            # while foreground and other bots are using it.
            limits=dict(request.extensions.get('timeout') or {})
            # Socket inactivity only; a continuously streaming compression has
            # no independent total runtime deadline.
            limits['read']=SUMMARY_READ_IDLE_SECONDS
            request.extensions['timeout']=limits
            from model_cache import record_diagnostic
            record_diagnostic(wire['attempt'].get('lease'),{'kind':'summary_timeout_budget','phase':wire['attempt']['phase'],'attemptId':wire['attempt'].get('attemptId'),
                **{name+'TimeoutSeconds':limits.get(name) for name in ('read','pool','write','connect')}})
        try:response=await super().handle_async_request(request)
        except BaseException as error:
            if read and isinstance(error,httpx.TimeoutException):
                wire['attempt']['timeoutPhase']={httpx.ConnectTimeout:'connect',httpx.PoolTimeout:'pool',
                    httpx.WriteTimeout:'write',httpx.ReadTimeout:'first_output'}.get(type(error),'transport')
            transport_result(wire,'canceled' if isinstance(error,asyncio.CancelledError) else 'unknown',type(error).__name__)
            raise
        if wire:wire['attempt']['headersReceived']=True
        limit=response_byte_limit(wire,response)
        length=response.headers.get('content-length','')
        if response.headers.get('content-encoding','identity').lower()!='identity' or (length.isdecimal() and (len(length)>12 or int(length)>limit)):
            await response.aclose()
            transport_result(wire,'failed','response_size_or_encoding',response.status_code)
            raise httpx.ReadError('Model response encoding or size is not supported')
        is_sse=bool(wire and response.is_success
            and response.headers.get('content-type','').partition(';')[0].strip().lower()=='text/event-stream')
        sse_summary=bool(is_sse and wire['attempt']['phase'] in ('small_summary','big_merge'))
        response.stream=LimitedStream(response.stream,wire,response.status_code,limit,sse_summary=sse_summary,sse_observe=is_sse)
        if capture:
            capture.status=response.status_code
            response.stream=CaptureStream(response.stream,capture)
        if read and response.is_success and response.headers.get('content-type','').partition(';')[0].strip().lower()=='application/json':
            # Some endpoints ignore streaming. Keep only the already bounded
            # body, owned by this attempt, so the SDK can parse it as JSON.
            if wire['attempt'].get('streamRequested'):
                read.json_reply=await response.aread()
        return response

def public_ip(value):
    address=ipaddress.ip_address(value)
    if not address.is_global or address.is_multicast:return False
    if isinstance(address,ipaddress.IPv6Address):
        return address.ipv4_mapped is None and address in ipaddress.ip_network('2000::/3') and address not in ipaddress.ip_network('2001::/23') and address not in ipaddress.ip_network('2001:db8::/32') and address not in ipaddress.ip_network('2002::/16')
    return address not in ipaddress.ip_network('192.0.0.0/24') and address not in ipaddress.ip_network('192.88.99.0/24')

class GuardedBackend:
    def __init__(self,backend,trusted=False):self.backend,self.trusted=backend,trusted
    async def connect_tcp(self,host,port,timeout=None,local_address=None,socket_options=None):
        host=host.decode() if isinstance(host,bytes) else host
        loop=asyncio.get_running_loop()
        deadline=loop.time()+timeout if timeout is not None else None
        try:
            answers=await asyncio.wait_for(loop.getaddrinfo(host,port,type=socket.SOCK_STREAM),timeout=min(timeout or 10,10))
        except TimeoutError as error:
            raise httpcore.ConnectTimeout('Model DNS lookup timed out') from error
        addresses=list(dict.fromkeys(a[4][0] for a in answers))
        if not addresses or (self.trusted!=(host,port) and any(not public_ip(a) for a in addresses)):
            raise httpx.ConnectError('Model endpoint cannot access local, private or reserved addresses')
        # HTTPcore performs TLS with the request's original host after receiving
        # this stream. Connecting to a checked numeric address prevents rebinding.
        error=None
        for address in addresses[:4]:
            remaining=deadline-loop.time() if deadline is not None else 10
            if remaining<=0:raise httpcore.ConnectTimeout('Model connection timed out') from error
            try:return await self.backend.connect_tcp(address,port,timeout=min(remaining,10),local_address=local_address,socket_options=socket_options)
            except (OSError,httpcore.ConnectError,httpcore.ConnectTimeout) as caught:error=caught
        if isinstance(error,httpcore.ConnectTimeout):raise error
        raise httpx.ConnectError('Model connection failed') from error
    async def connect_unix_socket(self,*args,**kwargs):raise httpx.ConnectError('Unix model sockets are disabled')
    async def sleep(self,seconds):await self.backend.sleep(seconds)

def client(config):
    url=urlsplit(config.get('api_base',''))
    if url.scheme not in ('http','https') or not url.hostname or url.username or url.password or url.query or url.fragment:
        raise ValueError('Invalid model Base URL')
    port=url.port or (443 if url.scheme=='https' else 80)
    authority='['+url.hostname+']' if ':' in url.hostname else url.hostname
    origin=url.scheme+'://'+authority+((':'+str(port)) if port!=(443 if url.scheme=='https' else 80) else '')
    trusted=origin in [x.strip() for x in os.getenv('FISHBOT_MODEL_ALLOWED_PRIVATE_ORIGINS','').split(',')]
    from astrbot.core.utils.network_utils import _SYSTEM_SSL_CTX
    transport=GuardedTransport(verify=_SYSTEM_SSL_CTX,trust_env=False,retries=0,limits=httpx.Limits(max_connections=8,max_keepalive_connections=2))
    pool=transport._pool
    if not hasattr(pool,'_network_backend'):raise RuntimeError('Pinned HTTPcore network backend changed; refusing unguarded model traffic')
    pool._network_backend=GuardedBackend(pool._network_backend,(url.hostname,port) if trusted else None)
    return httpx.AsyncClient(transport=transport,trust_env=False,follow_redirects=False)

def install():
    from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial
    ProviderOpenAIOfficial._create_http_client=lambda self,config:client(config)
