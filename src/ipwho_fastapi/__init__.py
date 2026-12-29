"""IPWho.org IP geolocation for FastAPI. API reference: https://www.ipwho.org/docs"""

from ._core import IPWho, IPWhoError
from ._version import __version__
from .middleware import IPWhoMiddleware
from .rules import CountryBlocked, IPWhoDep, allow_countries, block_countries, get_ipwho

__all__ = [
    "CountryBlocked",
    "IPWho",
    "IPWhoDep",
    "IPWhoError",
    "IPWhoMiddleware",
    "allow_countries",
    "block_countries",
    "get_ipwho",
    "__version__",
]
