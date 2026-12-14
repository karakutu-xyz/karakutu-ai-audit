"""Redact network diagnostics before URLs or credentials can reach logs."""
import logging

# The clients log request URLs, headers and SDK exceptions, including at DEBUG. Keep a
# diagnostic event while stripping their potentially sensitive message and exception.
class _NetworkLogRedactor(logging.Filter):
    def filter(self, record):
        record.msg = "Network client diagnostic redacted"
        record.args = ()
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        return True


for _logger_name in ('httpx', 'httpcore.connection', 'httpcore.socks', 'httpcore.proxy',
                     'httpcore.http11', 'httpcore.http2', 'openai._base_client',
                     'openai._response', 'openai._legacy_response'):
    logging.getLogger(_logger_name).addFilter(_NetworkLogRedactor())

