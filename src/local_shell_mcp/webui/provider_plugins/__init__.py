"""Provider plugin metadata boundary (not yet enabled in the channel API)."""
from __future__ import annotations

from urllib.parse import urlsplit

# Map only known protocol families. Never guess the protocol of an unknown SDK.
_SDK_PROTOCOLS = {
    '@ai-sdk/openai-compatible': 'openai',
    '@ai-sdk/openai': 'openai-responses',
    '@ai-sdk/anthropic': 'anthropic',
    '@ai-sdk/google': 'google',
}


def model_channel_metadata(model: dict) -> dict:
    """Project a plugin model onto LSM's existing protocol and budget vocabulary.

    The caller must retain the plugin's catalog ID separately from its wire ID.
    This projection contains no credentials or executable hook values.
    """
    protocol = _SDK_PROTOCOLS.get(model.get('npm'))
    if protocol is None:
        raise ValueError('Unsupported provider plugin SDK')
    base = model.get('api')
    if not isinstance(base, str) or not base or len(base) > 2048:
        raise ValueError('A plugin model base URL is required')
    if any(ord(char) <= 32 for char in base):
        raise ValueError('Invalid plugin model base URL')
    url = urlsplit(base)
    if (not url.hostname or url.username is not None or url.password is not None
            or url.query or url.fragment or url.port == 0 or not (
                url.scheme == 'https' or (url.scheme == 'http' and url.hostname in {
                    'localhost', '127.0.0.1', '::1',
                })
            )):
        raise ValueError('Invalid plugin model base URL')
    model_id = model.get('id')
    wire_id = model.get('apiId', model_id)
    if any(not isinstance(value, str) or not value or len(value) > 512
           or any(ord(char) < 32 for char in value) for value in (model_id, wire_id)):
        raise ValueError('Invalid plugin model identifier')
    result = {'provider': protocol, 'base_url': base.rstrip('/'),
              'model': model_id, 'wire_model': wire_id}
    for source, target in (('context', 'context_window'), ('output', 'max_output_tokens')):
        value = model.get(source)
        if type(value) is int and value > 0:
            result[target] = value
    return result
