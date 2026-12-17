"""Offline coverage for provider error categories and pre-send recovery boundaries."""
from __future__ import annotations

import errno
import socket
import ssl
import unittest
from unittest.mock import patch

import httpx

from providers import (
    AnthropicProvider, DeepSeekProvider, GeminiAIStudioProvider, GeminiVertexProvider,
    OpenAIProvider, OpenAIResponsesProvider, ProviderResponse,
)
from providers.base import transport_error_kind


PROVIDERS = (OpenAIProvider, OpenAIResponsesProvider, AnthropicProvider, DeepSeekProvider,
             GeminiAIStudioProvider, GeminiVertexProvider)


class TransportClassificationTests(unittest.TestCase):
    def test_nested_connection_causes(self):
        for cause, expected in (
            (OSError(errno.ENETUNREACH, 'network unreachable'), 'network_unreachable'),
            (socket.gaierror(socket.EAI_AGAIN, 'temporary DNS failure'), 'network_unreachable'),
            (socket.gaierror(socket.EAI_NONAME, 'unknown host'), 'dns_error'),
            (ssl.SSLCertVerificationError('invalid certificate'), 'certificate_error'),
            (ExceptionGroup('multiple addresses', [ConnectionRefusedError(), ssl.SSLError()]), 'certificate_error'),
            (PermissionError('access denied'), 'invalid_request'),
            (ValueError('invalid host'), 'invalid_request'),
            (httpx.ProxyError('407 Proxy Authentication Required'), 'proxy_error'),
        ):
            with self.subTest(cause=cause):
                exc = httpx.ConnectError('all attempts failed')
                exc.__cause__ = OSError('wrapped')
                exc.__cause__.__context__ = cause
                self.assertEqual(transport_error_kind(exc), expected)

    def test_non_connection_failures(self):
        for error, expected in (
            (httpx.ConnectError('[SSL: CERTIFICATE_VERIFY_FAILED]'), 'certificate_error'),
            (httpx.ConnectError('[Errno 11001] getaddrinfo failed'), 'dns_error'),
            (httpx.ConnectError('Network is unreachable'), 'network_unreachable'),
            (socket.gaierror(socket.EAI_NONAME, 'unknown host'), 'dns_error'),
            (httpx.UnsupportedProtocol('no scheme'), 'invalid_request'),
            (httpx.InvalidURL('invalid host'), 'invalid_request'),
            (httpx.ProxyError('407 Proxy Authentication Required'), 'proxy_error'),
            (httpx.RemoteProtocolError('incomplete response'), 'stream_interrupted'),
            (httpx.ReadError('closed'), 'stream_interrupted'),
            (httpx.ReadTimeout('timeout'), 'read_timeout'),
            (httpx.WriteTimeout('timeout'), None),
            (httpx.PoolTimeout('timeout'), None),
            (ValueError('ConnectError'), None),
        ):
            with self.subTest(error=error):
                self.assertEqual(transport_error_kind(error), expected)
        self.assertIsNone(ProviderResponse(ok=True, text='success').error_kind)
        self.assertIsNone(ProviderResponse(ok=False, error='ConnectError').error_kind)
        self.assertEqual(ProviderResponse(ok=False, status_code=429).error_kind, 'rate_limit')


class ProviderNetworkTests(unittest.IsolatedAsyncioTestCase):
    async def request(self, cls, method, handler):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            provider = cls(http=http, api_key='test', base_url='https://example.invalid', model='test')
            return await getattr(provider, method)(messages=[{'role': 'user', 'content': 'hello'}])

    async def test_connect_errors_keep_original_message_and_status(self):
        for error, kind in ((httpx.ConnectError, 'connect_error'), (httpx.ConnectTimeout, 'connect_timeout')):
            def fail(request):
                raise error('offline', request=request)

            for cls in PROVIDERS:
                for method in ('chat', 'chat_stream'):
                    with self.subTest(provider=cls.__name__, method=method, kind=kind):
                        response = await self.request(cls, method, fail)
                        self.assertFalse(response.ok)
                        self.assertEqual(response.error_kind, kind)
                        self.assertEqual(response.status_code, 0 if cls is AnthropicProvider else None)
                        message = 'Gemini request failed: offline' if cls in (GeminiAIStudioProvider, GeminiVertexProvider) else 'offline'
                        self.assertEqual(response.error, message)

    async def test_missing_error_detail_has_same_kind_in_both_responses_paths(self):
        def fail(request):
            raise httpx.ConnectError('', request=request)

        for method, expected_text in (('chat', ''), ('chat_stream', 'ConnectError')):
            reply = await self.request(OpenAIResponsesProvider, method, fail)
            self.assertEqual(reply.error_kind, 'connect_error')
            self.assertEqual(reply.error, expected_text)

    async def test_connection_error_after_headers_cannot_trigger_network_recovery(self):
        class BrokenStream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b': heartbeat\n\n'
                raise httpx.ConnectError('lost after headers')

        for cls in PROVIDERS:
            with self.subTest(provider=cls.__name__):
                reply = await self.request(cls, 'chat_stream', lambda _: httpx.Response(200, stream=BrokenStream()))
                self.assertFalse(reply.ok)
                self.assertEqual(reply.error_kind, 'stream_interrupted')
                self.assertFalse(reply.tool_calls)

    async def test_http_errors_are_never_inferred_from_message_text(self):
        def unauthorized(request):
            return httpx.Response(401, json={'error': {'message': 'ConnectError'}})

        with patch.object(AnthropicProvider, '_dump_error_payload'):
            for cls in PROVIDERS:
                for method in ('chat', 'chat_stream'):
                    with self.subTest(provider=cls.__name__, method=method):
                        reply = await self.request(cls, method, unauthorized)
                        self.assertEqual(reply.status_code, 401)
                        self.assertEqual(reply.error_kind, 'authentication_error')
