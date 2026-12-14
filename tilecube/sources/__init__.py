"""Source registry: maps the ``source:`` field of a dataset YAML to a class."""

from .cfs import CfsNceiSource
from .cfsr import CfsrGdexSource
from .cpc_psl import CpcPslSource
from .arco import Era5ArcoGeoSource, Era5ArcoTimeSource
from .edh import Era5EdhSource
from .era5 import Era5CdsSource
from .ftp_geotiff import FtpGeotiffSource
from .http_geotiff import HttpGeotiffSource

SOURCES = {
    "http_geotiff": HttpGeotiffSource,
    "ftp_geotiff": FtpGeotiffSource,
    "era5_cds": Era5CdsSource,
    "era5_edh": Era5EdhSource,
    "era5_arco_geo": Era5ArcoGeoSource,
    "era5_arco_time": Era5ArcoTimeSource,
    "cfs_ncei": CfsNceiSource,
    "cfsr_gdex": CfsrGdexSource,
    "cpc_psl": CpcPslSource,
}
