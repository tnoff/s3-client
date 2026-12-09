import pytest

from s3_client import ObjectStorageException, config_from_env
from s3_client.protocol import S3Protocol, protocol_for
from tests.helpers import ENV


def test_an_s3_config_speaks_the_s3_protocol():
    assert isinstance(protocol_for(config_from_env(ENV)), S3Protocol)


def test_a_config_no_protocol_knows_is_refused():
    with pytest.raises(ObjectStorageException, match='No protocol for a str'):
        protocol_for('not a config')


@pytest.mark.parametrize('etag, md5', [
    ('"d41d8cd98f00b204e9800998ecf8427e"', 'd41d8cd98f00b204e9800998ecf8427e'),
    ('d41d8cd98f00b204e9800998ecf8427e', 'd41d8cd98f00b204e9800998ecf8427e'),
    ('"d41d8cd98f00b204e9800998ecf8427e-3"', None),  # a multipart upload's
    ('', None),
])
def test_only_a_plain_etag_stands_for_an_md5(etag, md5):
    assert protocol_for(config_from_env(ENV)).md5_of_etag(etag) == md5
