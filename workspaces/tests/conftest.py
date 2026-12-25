import pytest
from django.core.cache import cache


@pytest.fixture(autouse=True)
def _isolate_storage_and_cache(settings, tmp_path):
    settings.PRIVATE_MEDIA_ROOT = tmp_path / "private_media"
    settings.KEYSPACE_USE_S3 = False
    cache.clear()
    yield
    cache.clear()
