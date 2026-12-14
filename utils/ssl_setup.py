"""Configure SSL trust store before any network imports or requests."""
import logging
import os
from pathlib import Path
import sys

_CONFIGURED_BACKEND: str | None = None
_CA_ENV_VARS = ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE")


def _clear_invalid_ca_env() -> None:
    """Remove external CA bundle env vars that point to missing files."""
    for key in _CA_ENV_VARS:
        value = os.environ.get(key)
        if value and not Path(value).is_file():
            os.environ.pop(key, None)


def configure_ssl() -> str:
    """Inject system root certificates via truststore, falling back to certifi."""
    global _CONFIGURED_BACKEND
    if _CONFIGURED_BACKEND is not None:
        return _CONFIGURED_BACKEND

    _clear_invalid_ca_env()

    if sys.version_info >= (3, 10):
        try:
            import truststore

            truststore.inject_into_ssl()
            _CONFIGURED_BACKEND = "truststore"
            return _CONFIGURED_BACKEND
        except Exception as exc:
            logging.getLogger(__name__).debug("truststore injection failed, falling back to certifi: %s", exc)

    try:
        import certifi

        ca_bundle = certifi.where()
        if ca_bundle and Path(ca_bundle).is_file():
            os.environ["SSL_CERT_FILE"] = ca_bundle
            os.environ["REQUESTS_CA_BUNDLE"] = ca_bundle
            _CONFIGURED_BACKEND = "certifi"
            return _CONFIGURED_BACKEND
    except Exception as exc:
        logging.getLogger(__name__).debug("certifi fallback unavailable: %s", exc)

    _CONFIGURED_BACKEND = "default"
    return _CONFIGURED_BACKEND
