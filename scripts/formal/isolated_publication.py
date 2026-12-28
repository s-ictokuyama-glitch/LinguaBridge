"""Create HTTP-only test sites without reading or renewing classroom certificates."""

from tempfile import TemporaryDirectory

from server.config import ServerConfig
from server.publication import Publication


def isolated_publication(server: ServerConfig) -> Publication:
    # With auto_cert off, Publication inspects certificates only at startup.
    with TemporaryDirectory(prefix="linguabridge-formal-certs-") as directory:
        return Publication(ServerConfig(
            advertise_ip=server.advertise_ip,
            http_port=server.http_port,
            https_port=server.https_port,
            cert_dir=directory,
            auto_cert=False,
        ))
