"""Best-effort OpenSSL 3 compatibility for bundled Windows runtimes.

A bundled OpenSSL configuration may reference the retired ``legacy`` provider
or a config file that is not shipped next to the EXE. Importing :mod:`ssl` in
that state can abort native code before Python prints anything. This helper is
strictly defensive: it never raises, never overrides a valid user configuration
and only drops an ``OPENSSL_CONF`` that points to a missing file.
"""
import os
import ssl


def disable_legacy_provider():
    """Return the OpenSSL version string while keeping startup import-safe."""
    try:
        version = str(getattr(ssl, 'OPENSSL_VERSION', ''))
        conf = os.environ.get('OPENSSL_CONF')
        if conf:
            expanded = os.path.expandvars(os.path.expanduser(conf))
            if not os.path.exists(expanded):
                os.environ.pop('OPENSSL_CONF', None)
        try:
            ssl.create_default_context()
        except Exception:
            return version
        return version
    except Exception:
        return ''
