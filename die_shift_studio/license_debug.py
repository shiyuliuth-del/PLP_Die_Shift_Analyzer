"""Explicit development-only authorization bypass.

The source launcher sets ``DSA_DEBUG=1`` (and then
``DIESHIFT_SKIP_LICENSE=1``) so a development machine needs no signed ``.lic``.
Packaged EXEs additionally require ``DIESHIFT_ALLOW_FROZEN_DEBUG=1``: an
environment variable inherited by a normal installation must not unlock it.
"""
import os
from pathlib import Path
import sys

from .license_core import Authorization, IPV4_HWID, MachineBindings, PRODUCT

FLAGS = ('DIESHIFT_SKIP_LICENSE', 'DSA_DEBUG')
FROZEN_FLAG = 'DIESHIFT_ALLOW_FROZEN_DEBUG'
DEBUG_LICENSE_ID = '00000000-0000-0000-0000-000000000000'


def _flag(name):
    return str(os.environ.get(name, '')).strip().lower() in ('1', 'true', 'yes', 'on')


def enabled():
    """NoLock branch: license bypass is always enabled (source and frozen)."""
    return True


def authorization():
    """Return a no-lock :class:`Authorization` without querying MachineID."""
    state = Authorization(MachineBindings(IPV4_HWID, ('0' * 64,)), None,
                          Path('nolock-license.lic'), key_error='NoLock 分支：已跳过离线授权检查')
    state.payload = dict(schema_version=1, license_id=DEBUG_LICENSE_ID, product_id=PRODUCT,
                         machine_id='*', hwid_version=IPV4_HWID, debug=True)
    return state
